# SPDX-License-Identifier: Apache-2.0
"""What picking a customer, a template, an order or a product decides — on every path.

Each of these used to be decided by a form effect alone, so a record made through the API,
an import or an assistant (MCP) never got it: a quote without its template's terms and
validity, or sold by whoever keyed it rather than the account's owner after a change of
customer, a
template line priced at 0, a return with no customer, a price rule with no unit, a line
without its options' surcharge. They are
editable computes now: derived when the caller is silent, kept when the caller gives a
value, derived again when what they answer to changes — and still live on the form.

Each model is driven both ways: `create`/`update` as an API client does, and `new` +
`trigger_ui_effects` as the form does.
"""

import uuid
from datetime import date, timedelta

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class _Fixtures(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        unique = uuid.uuid4().hex[:6]
        Contact = get_model("Contact")
        cls.unique = unique
        cls.rep = (
            await get_model("User").create(
                name=f"Account Owner {unique}", email=f"owner_{unique}@test.com"
            )
        )[0]
        cls.customer = await Contact.create(
            name=f"Derived Customer {unique}", entity_type="Company", is_customer=True,
            salesperson=cls.rep.id,
        )
        cls.billing = await Contact.create(
            name="Accounts Payable", entity_type="Address", is_billing=True,
            parent=cls.customer.id,
        )
        cls.shipping = await Contact.create(
            name="Loading Dock", entity_type="Address", is_shipping=True,
            parent=cls.customer.id,
        )
        cls.other_customer = await Contact.create(
            name=f"Other Customer {unique}", entity_type="Company", is_customer=True,
        )
        cls.product = (
            await get_model("Product").create(
                name=f"Derived Widget {unique}", default_code=f"DW{unique}", sale_price=50.0,
                cost_price=20.0, sale_allowed=True, track_inventory=False,
            )
        )[0]
        cls.variant = await get_model("ProductVariant").filter(product=cls.product.id).first()


class TestOrderHeaderFollowsTheCustomer(_Fixtures):
    async def test_a_new_customer_written_through_the_api_brings_their_addresses(self):
        SaleOrder = get_model("SaleOrder")
        order = (await SaleOrder.create(contact=self.other_customer.id))[0]
        self.assertEqual(order.invoice_address_id, self.other_customer.id)

        await order.update(contact=self.customer.id)
        order = await SaleOrder.filter(id=order.id).first()
        self.assertEqual(order.invoice_address_id, self.billing.id)
        self.assertEqual(order.delivery_address_id, self.shipping.id)
        self.assertEqual(order.user_id, self.rep.id, "the account's owner sells it")

    async def test_addresses_the_caller_gives_are_kept(self):
        order = (
            await get_model("SaleOrder").create(
                contact=self.customer.id, delivery_address=self.billing.id
            )
        )[0]
        self.assertEqual(order.delivery_address_id, self.billing.id)
        self.assertEqual(order.invoice_address_id, self.billing.id)

    async def test_picking_the_customer_on_the_form(self):
        order = await get_model("SaleOrder").new({"contact": self.customer.id}, False)
        order, _changed = await order.trigger_ui_effects("contact")
        self.assertEqual(order.invoice_address.id, self.billing.id)
        self.assertEqual(order.delivery_address.id, self.shipping.id)
        self.assertEqual(order.user.id, self.rep.id)


class TestOrderFollowsItsQuoteTemplate(_Fixtures):
    async def _template(self, **vals):
        return (
            await get_model("SaleQuoteTemplate").create(
                name=f"Derived Template {uuid.uuid4().hex[:6]}", **vals
            )
        )[0]

    async def test_an_order_created_from_a_template_takes_its_terms_and_validity(self):
        template = await self._template(validity_days=10, terms_conditions="Net 10, no returns.")
        order = (
            await get_model("SaleOrder").create(
                contact=self.customer.id, quote_template=template.id
            )
        )[0]
        self.assertEqual(order.validity_date, date.today() + timedelta(days=10))
        self.assertEqual(order.terms_conditions, "Net 10, no returns.")

    async def test_a_typed_validity_stands(self):
        template = await self._template(validity_days=10)
        agreed = date.today() + timedelta(days=45)
        order = (
            await get_model("SaleOrder").create(
                contact=self.customer.id, quote_template=template.id, validity_date=agreed
            )
        )[0]
        self.assertEqual(order.validity_date, agreed)

    async def test_typed_terms_stand(self):
        template = await self._template(terms_conditions="Template terms.")
        order = (
            await get_model("SaleOrder").create(
                contact=self.customer.id, quote_template=template.id,
                terms_conditions="Agreed by phone.",
            )
        )[0]
        self.assertEqual(order.terms_conditions, "Agreed by phone.")

    async def test_the_templates_button_states_the_validity(self):
        """Started from the template through the API, the quote carries its window."""
        template = await self._template(validity_days=10)
        await get_model("SaleQuoteTemplate").action_create_quote(
            [template], contact=self.customer.id
        )
        order = await get_model("SaleOrder").filter(quote_template=template.id).first()
        self.assertEqual(order.validity_date, date.today() + timedelta(days=10))

    async def test_without_a_template_a_quote_is_valid_for_thirty_days(self):
        order = (await get_model("SaleOrder").create(contact=self.customer.id))[0]
        self.assertEqual(order.validity_date, date.today() + timedelta(days=30))

    async def test_picking_the_template_on_the_form(self):
        template = await self._template(validity_days=12, terms_conditions="Form terms.")
        order = await get_model("SaleOrder").new(
            {"contact": self.customer.id, "quote_template": template.id}, False
        )
        order, _changed = await order.trigger_ui_effects("quote_template")
        self.assertEqual(order.validity_date, date.today() + timedelta(days=12))
        self.assertEqual(order.terms_conditions, "Form terms.")

    async def test_the_templates_own_line_text_survives_the_form(self):
        """A line the template effect builds carries the template's description; re-running
        the line's calculations afterwards replaced it with the product's."""
        template = await self._template()
        await get_model("SaleQuoteTemplateLine").create(
            template=template.id, product_variant=self.variant.id,
            description="Template's own words", quantity=2,
        )
        order = await get_model("SaleOrder").new(
            {"contact": self.customer.id, "quote_template": template.id}, False
        )
        order, _changed = await order.trigger_ui_effects("quote_template")
        product_lines = [line for line in order.lines if line.product_variant_id]
        self.assertEqual([line.description for line in product_lines], ["Template's own words"])


class TestTemplateLineFollowsItsProduct(_Fixtures):
    async def _template(self):
        return (
            await get_model("SaleQuoteTemplate").create(name=f"Lines {uuid.uuid4().hex[:6]}")
        )[0]

    async def test_a_line_created_with_only_its_product(self):
        template = await self._template()
        line = (
            await get_model("SaleQuoteTemplateLine").create(
                template=template.id, product_variant=self.variant.id
            )
        )[0]
        self.assertIn(self.product.name, line.description)
        self.assertEqual(line.uom_id, self.product.uom_id)
        self.assertEqual(line.unit_price, 50.0)

    async def test_a_zero_price_the_author_gives_stands(self):
        """Zero is the template's own instruction: price it on the quote's pricelist."""
        template = await self._template()
        line = (
            await get_model("SaleQuoteTemplateLine").create(
                template=template.id, product_variant=self.variant.id, unit_price=0.0,
                description="As written",
            )
        )[0]
        self.assertEqual(line.unit_price, 0.0)
        self.assertEqual(line.description, "As written")

    async def test_picking_the_product_on_the_form(self):
        template = await self._template()
        line = await get_model("SaleQuoteTemplateLine").new(
            {"template": template.id, "product_variant": self.variant.id, "quantity": 1.0},
            False,
        )
        line, _changed = await line.trigger_ui_effects("product_variant")
        self.assertIn(self.product.name, line.description)
        self.assertEqual(line.unit_price, 50.0)


class TestReturnFollowsItsOrder(_Fixtures):
    async def _confirmed_order(self):
        order = (
            await get_model("SaleOrder").create(
                contact=self.customer.id,
                lines=[["create", {"product_variant": self.variant.id, "quantity": 2}]],
            )
        )[0]
        await order.action_confirm()
        return await get_model("SaleOrder").filter(id=order.id).first()

    async def test_a_return_created_with_only_its_order(self):
        order = await self._confirmed_order()
        ret = (await get_model("SaleReturn").create(sale_order=order.id))[0]
        self.assertEqual(ret.contact_id, self.customer.id)
        self.assertEqual(ret.currency_id, order.currency_id)

    async def test_picking_the_order_on_the_form(self):
        order = await self._confirmed_order()
        ret = await get_model("SaleReturn").new({"sale_order": order.id}, False)
        ret, _changed = await ret.trigger_ui_effects("sale_order")
        self.assertEqual(ret.contact.id, self.customer.id)
        self.assertEqual(ret.currency.id, order.currency_id)


class TestPriceRuleFollowsItsProduct(_Fixtures):
    async def _pricelist(self):
        return (
            await get_model("Pricelist").create(
                name=f"Rules {uuid.uuid4().hex[:6]}",
                currency=(await get_model("Currency").filter(name="USD").first()).id,
            )
        )[0]

    async def test_a_product_rule_is_in_the_products_unit(self):
        item = (
            await get_model("PricelistItem").create(
                pricelist=(await self._pricelist()).id, applied_on="Product",
                product=self.product.id, rule_type="Fixed Price", fixed_price=40.0,
            )
        )[0]
        self.assertEqual(item.product_uom_id, self.product.uom_id)

    async def test_a_rule_over_every_product_has_no_unit(self):
        item = (
            await get_model("PricelistItem").create(
                pricelist=(await self._pricelist()).id, applied_on="All Products",
                rule_type="Discount", discount_pct=5.0,
            )
        )[0]
        self.assertIsNone(item.product_uom_id)

    async def test_picking_the_product_on_the_form(self):
        item = await get_model("PricelistItem").new(
            {"pricelist": (await self._pricelist()).id, "applied_on": "Product",
             "product": self.product.id, "rule_type": "Fixed Price", "fixed_price": 1.0},
            False,
        )
        item, _changed = await item.trigger_ui_effects("product")
        self.assertEqual(item.product_uom.id, self.product.uom_id)


class TestLineOptionsSurcharge(_Fixtures):
    async def test_a_line_carrying_an_option_is_surcharged_for_it(self):
        """The options a line carries add their surcharge on every path — the option price
        used to be added only by the form effect."""
        Attribute = get_model("ProductAttribute")
        Value = get_model("ProductAttributeValue")
        attribute = (
            await Attribute.create(name=f"Gift Wrap {self.unique}", default_create_variant="Never")
        )[0]
        wrap = (
            await Value.create(attribute=attribute.id, name="Gift Box", price_extra=4.0)
        )[0]
        order = (
            await get_model("SaleOrder").create(
                contact=self.customer.id,
                lines=[["create", {
                    "product_variant": self.variant.id, "quantity": 1,
                    "no_variant_values": [["link", [wrap.id]]],
                }]],
            )
        )[0]
        line = await get_model("SaleOrderLine").filter(order=order.id).first()
        self.assertEqual(line.option_price_extra, 4.0)
        self.assertEqual(line.price_unit_original, 50.0)
        self.assertEqual(line.unit_price, 54.0)
        self.assertIn("Gift Box", line.description)


class TestDerivingAPageOfLines(TestCase):
    """A page of lines is derived with lookups per LEVEL, not per line — a 500-line import
    must not pay a price, cost, tax and description lookup for each one."""

    PRODUCTS = 6

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        unique = uuid.uuid4().hex[:6]
        cls.customer = await get_model("Contact").create(
            name=f"Page Cost Customer {unique}", entity_type="Company", is_customer=True
        )
        cls.variants = []
        for index in range(cls.PRODUCTS):
            product = await get_model("Product").create(
                name=f"Page Cost Item {unique} {index}", sale_price=10.0 + index,
                cost_price=5.0, sale_allowed=True, track_inventory=False,
            )
            cls.variants.append(
                await get_model("ProductVariant").filter(product=product.id).first()
            )

    async def _order(self, lines: int):
        commands = [
            ["create", {"product_variant": self.variants[i % self.PRODUCTS].id, "quantity": 1 + i}]
            for i in range(lines)
        ]
        async with self.count_queries() as statements:
            order = await get_model("SaleOrder").create(contact=self.customer.id, lines=commands)
            await get_model("SaleOrder").flush()
        return order[0], statements

    async def test_every_line_is_priced_and_described(self):
        order, _ = await self._order(12)
        lines = await get_model("SaleOrderLine").filter(order=order.id).order_by("id ASC").all()
        for index, line in enumerate(lines):
            self.assertEqual(line.unit_price, 10.0 + index % self.PRODUCTS, line.description)
            self.assertIn("Page Cost Item", line.description)

    async def test_thirty_lines_cost_about_what_one_does(self):
        _, one = await self._order(1)
        _, thirty = await self._order(30)
        extra = len(thirty) - len(one)
        # A ceiling with headroom (see TestCase.count_queries): it catches a lookup per line
        # coming back, which is ~4 queries a line, 120+ here.
        self.assertLessEqual(extra, 60, "\n".join(thirty))
