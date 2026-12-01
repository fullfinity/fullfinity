# SPDX-License-Identifier: Apache-2.0
"""What a repair order derives holds however it was raised — not only on the form.

A form effect runs only when a person changes a field on a screen. A repair raised through
the REST API, an import or an assistant never runs one, so every value only an effect filled
came out missing: a part billed at 0 with no cost, an order with no parts location, no
invoice address, no name for the item. Each of those is an editable stored compute now;
these drive the API path (create with the trigger only), the caller's own value standing, a
later write of the trigger deriving again, and the form path.

Run with:
    ./fullfinity-server -c config.yaml test --module repair -k test_derives_on_every_path
"""

import uuid

from fullfinity.engine.base import get_model, get_user_company
from fullfinity.engine.testing import TestCase


class _RepairFixture(TestCase):

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.tag = uuid.uuid4().hex[:6]
        cls.company = await get_user_company(None)
        await cls.company.fetch_related("currency")
        cls.tax = (await get_model("Tax").create(name=f"Repair Derive VAT {cls.tag}", rate=20.0))[0]
        product = (await get_model("Product").create(
            name=f"Repair Derive Part {cls.tag}", sale_price=40.0, cost_price=25.0,
            track_inventory=False, currency=cls.company.currency.id,
        ))[0]
        await product.update(sale_taxes=[["set", [cls.tax.id]]])
        await product.fetch_related("uom")
        cls.unit = product.uom
        cls.dozen = await get_model("UoM").filter(category=cls.unit.category_id, factor=12.0).first()
        cls.variant = await get_model("ProductVariant").filter(product=product.id).first()
        other = (await get_model("Product").create(
            name=f"Repair Derive Other {cls.tag}", sale_price=7.0, cost_price=3.0,
            track_inventory=False, currency=cls.company.currency.id,
        ))[0]
        cls.other_variant = await get_model("ProductVariant").filter(product=other.id).first()
        Contact = get_model("Contact")
        cls.customer = (await Contact.create(
            name=f"Repair Derive Customer {cls.tag}", is_customer=True, entity_type="Company",
        ))[0]
        cls.billing = (await Contact.create(
            name=f"Repair Derive Billing {cls.tag}", parent=cls.customer.id,
            entity_type="Address", is_billing=True,
        ))[0]
        cls.warehouse = await get_model("Warehouse").default_for(cls.company.id)

    async def _order(self, **vals):
        vals.setdefault("contact", self.customer.id)
        vals.setdefault("repair_kind", "Job Work")
        return (await get_model("RepairOrder").create(**vals))[0]


class RepairLineDerivesFromProductTest(_RepairFixture):

    async def test_an_api_line_carries_what_the_product_decides(self):
        Line = get_model("RepairOrderLine")
        order = await self._order()
        line = (await Line.create(repair_order=order.id, product_variant=self.variant.id))[0]
        line = await Line.filter(id=line.id).prefetch_related("taxes").first()

        self.assertEqual(line.description, self.variant.display_name)
        self.assertEqual(line.uom_id, self.unit.id)
        self.assertEqual(line.unit_price, 40.0, "0 here is the line the API used to store")
        self.assertEqual(line.cost, 25.0)
        self.assertEqual([t.id for t in line.taxes], [self.tax.id])

    async def test_what_the_caller_gives_stands(self):
        Line = get_model("RepairOrderLine")
        order = await self._order()
        line = (await Line.create(
            repair_order=order.id, product_variant=self.variant.id,
            description="As quoted", unit_price=33.0, cost=11.0, taxes=[["set", []]],
        ))[0]
        line = await Line.filter(id=line.id).prefetch_related("taxes").first()
        self.assertEqual(line.description, "As quoted")
        self.assertEqual(line.unit_price, 33.0)
        self.assertEqual(line.cost, 11.0)
        self.assertEqual(list(line.taxes or []), [], "an empty set is an answer: untaxed")

        # A write that is not the product leaves a negotiated price alone.
        await line.update(quantity=4.0)
        line = await Line.filter(id=line.id).first()
        self.assertEqual(line.unit_price, 33.0)

    async def test_a_labor_line_without_a_product_keeps_its_typed_price(self):
        Line = get_model("RepairOrderLine")
        order = await self._order()
        line = (await Line.create(
            repair_order=order.id, display_type="Labor", description="Diagnosis",
            unit_price=60.0,
        ))[0]
        line = await Line.filter(id=line.id).first()
        self.assertEqual(line.description, "Diagnosis")
        self.assertEqual(line.unit_price, 60.0)

    async def test_changing_the_product_or_unit_derives_again(self):
        Line = get_model("RepairOrderLine")
        order = await self._order()
        line = (await Line.create(
            repair_order=order.id, product_variant=self.other_variant.id, unit_price=99.0,
        ))[0]

        await line.update(product_variant=self.variant.id)
        line = await Line.filter(id=line.id).first()
        self.assertEqual(line.unit_price, 40.0)
        self.assertEqual(line.cost, 25.0)
        self.assertEqual(line.description, self.variant.display_name)

        if self.dozen is None:
            self.skipTest("no 12x unit in the product's unit category")
        await line.update(uom=self.dozen.id)
        line = await Line.filter(id=line.id).first()
        self.assertEqual(line.unit_price, 480.0, "a dozen costs twelve of the base unit")

    async def test_the_form_derives_the_same_line(self):
        Line = get_model("RepairOrderLine")
        order = await self._order()
        on_form = await Line.new({"repair_order": order.id, "product_variant": self.variant.id}, False)
        on_form, changed = await on_form.trigger_ui_effects("product_variant")

        self.assertEqual(on_form.unit_price, 40.0)
        self.assertEqual(on_form.cost, 25.0)
        self.assertEqual(on_form.description, self.variant.display_name)
        for field in ("unit_price", "cost", "description", "uom", "taxes"):
            self.assertIn(field, changed, f"{field} derived but never reported to the browser")

    async def test_clearing_the_product_on_the_form_clears_what_it_derived(self):
        Line = get_model("RepairOrderLine")
        order = await self._order()
        line = (await Line.create(repair_order=order.id, product_variant=self.variant.id))[0]
        on_form = await Line.new({"id": line.id, "product_variant": None}, False)
        on_form, _changed = await on_form.trigger_ui_effects("product_variant")
        self.assertEqual(on_form.unit_price, 0.0)
        self.assertEqual(on_form.cost, 0.0)
        self.assertFalse(on_form.description)

    async def test_a_page_of_lines_costs_about_what_one_does(self):
        variants = []
        for index in range(6):
            product = (await get_model("Product").create(
                name=f"Repair Page {self.tag} {index}", sale_price=10.0 + index,
                track_inventory=False, currency=self.company.currency.id,
            ))[0]
            variants.append(await get_model("ProductVariant").filter(product=product.id).first())

        async def raise_order(count):
            commands = [
                ["create", {"product_variant": variants[i % len(variants)].id, "quantity": 1 + i}]
                for i in range(count)
            ]
            Order = get_model("RepairOrder")
            async with self.count_queries() as statements:
                await Order.create(
                    contact=self.customer.id, repair_kind="Job Work", lines=commands,
                )
                await Order.flush()
            return statements

        one = await raise_order(1)
        thirty = await raise_order(30)
        # A ceiling with headroom (see TestCase.count_queries): a price, cost or tax lookup
        # per line coming back blows straight through it.
        self.assertLessEqual(len(thirty) - len(one), 60, "\n".join(thirty))


class RepairOrderDerivesTest(_RepairFixture):

    async def test_an_api_order_has_its_address_location_and_item(self):
        if self.warehouse is None:
            self.skipTest("no warehouse")
        await self.warehouse.fetch_related("location_stock")
        order = await self._order(
            repair_kind="For Sold Product", product_variant=self.variant.id,
            warehouse=self.warehouse.id,
        )
        order = await get_model("RepairOrder").filter(id=order.id).first()
        self.assertEqual(
            order.invoice_address_id, self.billing.id,
            "the customer's billing address, as every other document resolves it",
        )
        self.assertEqual(order.source_location_id, self.warehouse.location_stock.id)
        self.assertEqual(order.product_description, self.variant.display_name)

    async def test_a_sale_order_names_its_customer(self):
        sale = (await get_model("SaleOrder").create(contact=self.customer.id))[0]
        order = (await get_model("RepairOrder").create(
            sale_order=sale.id, repair_kind="Job Work", product_description="Returned unit",
        ))[0]
        order = await get_model("RepairOrder").filter(id=order.id).first()
        self.assertEqual(order.contact_id, self.customer.id)
        self.assertEqual(order.invoice_address_id, self.billing.id)

    async def test_what_the_caller_gives_stands_until_the_trigger_moves(self):
        RepairOrder = get_model("RepairOrder")
        order = await self._order(invoice_address=self.customer.id, product_description="Kept")
        order = await RepairOrder.filter(id=order.id).first()
        self.assertEqual(order.invoice_address_id, self.customer.id)
        self.assertEqual(order.product_description, "Kept")

        await order.update(product_variant=self.variant.id)
        order = await RepairOrder.filter(id=order.id).first()
        self.assertEqual(order.product_description, self.variant.display_name)

    async def test_the_form_derives_the_same_header(self):
        RepairOrder = get_model("RepairOrder")
        if self.warehouse is None:
            self.skipTest("no warehouse")
        await self.warehouse.fetch_related("location_stock")
        other = (await get_model("Contact").create(
            name=f"Repair Derive Other Customer {self.tag}", is_customer=True,
        ))[0]
        order = await self._order(contact=other.id)
        on_form = await RepairOrder.new({"id": order.id, "contact": self.customer.id}, False)
        on_form, changed = await on_form.trigger_ui_effects("contact")
        self.assertEqual(on_form.invoice_address.id, self.billing.id)
        self.assertIn("invoice_address", changed)

        on_form = await RepairOrder.new(
            {"id": order.id, "warehouse": self.warehouse.id, "source_location": None}, False
        )
        on_form, changed = await on_form.trigger_ui_effects("warehouse")
        self.assertEqual(on_form.source_location.id, self.warehouse.location_stock.id)
