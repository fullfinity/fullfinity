# SPDX-License-Identifier: Apache-2.0
"""The product configurator wizard: pick attribute values, resolve/create the variant,
and add (or reconfigure) an order line carrying the Never-mode options + custom text and
the summed surcharge. Exercises the transient-O2M path end-to-end via Model.new, like the
Return wizard tests."""

from fullfinity.engine.testing import TestCase
from datetime import date

from fullfinity.engine.base import get_model, get_user_company, UserError
from fullfinity.engine.context import ui_action_ctx


class _Request:
    """Just enough of a Request for an endpoint handler: it only reads the JSON body."""

    def __init__(self, payload):
        self._payload = payload

    async def json(self):
        return self._payload


class TestProductConfigurator(TestCase):
    async def _setup(self):
        Contact = get_model("Contact")
        Product = get_model("Product")
        ProductAttribute = get_model("ProductAttribute")
        ProductAttributeValue = get_model("ProductAttributeValue")
        Line = get_model("ProductTemplateAttributeLine")

        customer = await Contact.create(name="Config Customer", is_customer=True)

        color = await ProductAttribute.create(name="Colour", default_create_variant="Dynamic")
        red = await ProductAttributeValue.create(attribute=color, name="Red", price_extra=5.0)
        blue = await ProductAttributeValue.create(attribute=color, name="Blue")

        gift = await ProductAttribute.create(name="Gift Wrap", default_create_variant="Never")
        gift_yes = await ProductAttributeValue.create(attribute=gift, name="Gift Box", price_extra=3.0)

        eng = await ProductAttribute.create(name="Engraving", default_create_variant="Never")
        eng_val = await ProductAttributeValue.create(attribute=eng, name="Text", is_custom=True)

        product = await Product.create(
            name="Configurable Tee", track_inventory=False, sale_price=20.0,
            sale_allowed=True, has_variants=True,
        )
        await Line.create(product=product, attribute=color, value_ids=[["link", red.id], ["link", blue.id]])
        await Line.create(product=product, attribute=gift, value_ids=[["link", gift_yes.id]])
        await Line.create(product=product, attribute=eng, value_ids=[["link", eng_val.id]])
        product = await Product.filter(id=product.id).first()

        self.customer = customer
        self.product = product
        self.color, self.red, self.blue = color, red, blue
        self.gift, self.gift_yes = gift, gift_yes
        self.eng, self.eng_val = eng, eng_val

    async def _order(self):
        return await get_model("SaleOrder").create(contact=self.customer)

    @staticmethod
    def _pricing_ctx(order):
        """What the opening row hands the drawer — the pricing context, as `default_*`."""
        return {
            "default_pricelist": order.pricelist_id,
            "default_contact": order.contact_id,
            "default_date": order.date.isoformat(),
        }

    @staticmethod
    def _pricing(order):
        """The pricing context the drawer carries — what the opening row hands over."""
        return {"pricelist": order.pricelist_id, "contact": order.contact_id, "date": order.date}

    async def _inputs(self, defaults, choices, custom=None):
        """Build config-line submit dicts: choices maps attribute id -> value id."""
        custom = custom or {}
        rows = []
        for cl in defaults["config_lines"]:
            await cl.fetch_related("attribute", "attribute_line")
            attr_id = cl.attribute.id
            row = {"attribute": attr_id, "attribute_line": cl.attribute_line.id}
            if attr_id in choices:
                row["value"] = choices[attr_id]
                if choices[attr_id] in custom:
                    row["custom_value"] = custom[choices[attr_id]]
            rows.append(row)
        return rows

    async def _answers(self, order, choices, custom=None, quantity=1, line=None):
        """Drive the drawer end to end and return the answers it hands back.

        Reconfiguring opens it the way the client does — with the ctx the product effect
        asks for when re-asked — so the seeding under test is the seeding a user gets."""
        Configurator = get_model("ProductConfigurator")
        if line is not None:
            ctx = (await self._reask(order, line))["ctx"]
        else:
            ctx = {**self._pricing_ctx(order), "default_product": self.product.id}
        defaults = await Configurator._default_get(ctx)
        rows = await self._inputs(defaults, choices, custom=custom)
        vals = {
            **self._pricing(order),
            "product": self.product.id,
            "quantity": quantity,
            "config_lines": rows,
        }
        wiz = await Configurator.new(vals)
        result = await wiz.action_add()
        self.assertEqual(result["type"], "close")
        return result["values"]

    async def _reask(self, order, line, overrides=None, order_state=None):
        """Press the Product picker's Edit Configuration on `line`, through the endpoint.

        Exactly what the client posts: the row's values as they are on screen (the stored
        line, with `overrides` standing in for unsaved edits) and `{reask: "product"}` in
        the context. Returns the action the effect asked for (None if it asked nothing)."""
        from fullfinity.engine.api.api import perform_ui_effect

        await line.fetch_related("product_variant", "no_variant_values")
        vals = {
            "order": {"id": order.id, **({"state": order_state} if order_state else {})},
            "display_type": "Product",
            "product": line.product_id,
            "product_variant": line.product_variant_id,
            "quantity": line.quantity,
            "custom_values": dict(line.custom_values or {}),
            "no_variant_values": [{"id": v.id} for v in (line.no_variant_values or [])],
            **(overrides or {}),
        }
        out = await perform_ui_effect(
            _Request({
                **({"id": line.id} if line.id else {}),
                "field_name": "product",
                "init_mode": False,
                "vals": vals,
                "ctx": {"reask": "product"},
                "fields": ["product", "product_variant", "description", "unit_price"],
            }),
            "SaleOrderLine",
        )
        self.last_reask_response = out
        return out.get("_action")

    async def _row(self, order, values, line_id=None):
        """The row the browser is holding once the drawer's answers land in it.

        Built the way `/api/ui-effect` builds one — the answers written onto an in-memory
        line, then that line's OWN effect run over them. Everything past the answers
        (description, UoM, taxes, cost, price, the option surcharge) comes from there and
        nowhere else, which is the whole point: a configured line derives exactly like one
        picked straight from the grid.
        """
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        await order.fetch_related("pricelist", "currency")
        order_form = await SaleOrder.new(
            {
                "id": order.id,
                "contact": self.customer,
                "pricelist": order.pricelist,
                "currency": order.currency,
                "date": order.date,
            },
            init_mode=False,
        )
        row = await SaleOrderLine.new(
            {
                **({"id": line_id} if line_id else {}),
                "order": order_form,
                "display_type": "Product",
                "product": values["product"]["id"],
                "product_variant": values["product_variant"]["id"],
                "quantity": values["quantity"],
                "custom_values": values["custom_values"],
                "no_variant_values": [
                    ["set", [v["id"] for v in values["no_variant_values"]]]
                ],
            },
            init_mode=False,
        )
        row, _changed = await row.trigger_ui_effects("product_variant")
        return row

    async def _save(self, order, row, line=None):
        """Persist what the form is holding — the document's Save, for one line."""
        SaleOrderLine = get_model("SaleOrderLine")
        await row.fetch_related("no_variant_values", "taxes", "uom")
        vals = dict(
            product=row.product_id,
            product_variant=row.product_variant_id,
            description=row.description,
            quantity=row.quantity,
            uom=row.uom.id if row.uom else None,
            unit_price=row.unit_price,
            price_unit_original=row.price_unit_original,
            option_price_extra=row.option_price_extra,
            custom_values=row.custom_values,
            taxes=[["set", [t.id for t in (row.taxes or [])]]],
            no_variant_values=[["set", [v.id for v in (row.no_variant_values or [])]]],
        )
        if line is None:
            created = await SaleOrderLine.create(order=order.id, display_type="Product", **vals)
            return created[0]
        await line.update(**vals)
        return line

    async def _configure(self, order, choices, custom=None, quantity=1, line=None):
        """Drawer → row → save, as one call: the whole interaction a user performs."""
        values = await self._answers(order, choices, custom=custom, quantity=quantity, line=line)
        row = await self._row(order, values, line_id=line.id if line else None)
        return await self._save(order, row, line=line)

    async def test_answers_land_on_the_line_with_options_and_surcharge(self):
        await self._setup()
        order = await self._order()

        line = await self._configure(
            order,
            {self.color.id: self.red.id, self.gift.id: self.gift_yes.id, self.eng.id: self.eng_val.id},
            custom={self.eng_val.id: "Happy Birthday"},
            quantity=2,
        )

        await line.fetch_related(
            "product", "product_variant", "product_variant__attribute_values", "no_variant_values"
        )
        # The product is on the line as its own field — it is what was picked, and the
        # column that shows it must not depend on walking through the variant.
        self.assertEqual(line.product.id, self.product.id)
        # Variant carries only the Dynamic (variant-defining) value: Red.
        self.assertEqual(
            frozenset(av.id for av in line.product_variant.attribute_values), frozenset([self.red.id])
        )
        # Never-mode options ride on the line.
        self.assertEqual(
            {v.id for v in line.no_variant_values}, {self.gift_yes.id, self.eng_val.id}
        )
        self.assertEqual(line.custom_values, {str(self.eng_val.id): "Happy Birthday"})
        # Only the Never-mode surcharges ride on the line: 3 (Gift) + 0 (Engraving). Red is
        # variant-defining, so its 5 is already inside the variant's list price. Derived by
        # the LINE from the values it carries, not passed to it by the drawer.
        self.assertEqual(line.option_price_extra, 3.0)
        self.assertEqual(line.quantity, 2)

    async def test_the_drawer_writes_no_line_of_its_own(self):
        """The answers are handed back; the row the user is typing is what becomes a line.

        Creating one here is what forced the order to be saved first and reloaded after,
        discarding every other unsaved edit in the grid — and it is why a configured line
        used to arrive with no UoM, no taxes and no cost, since a line born in Python never
        runs the form effect that fills those in.
        """
        await self._setup()
        SaleOrder = get_model("SaleOrder")
        order = await self._order()

        await self._answers(order, {
            self.color.id: self.red.id,
            self.gift.id: self.gift_yes.id,
            self.eng.id: self.eng_val.id,
        }, custom={self.eng_val.id: "Hi"})

        order = await SaleOrder.filter(id=order.id).first()
        await order.fetch_related("lines")
        self.assertEqual([l for l in order.lines if l.display_type == "Product"], [])

    async def test_dynamic_variant_deduped_across_two_adds(self):
        await self._setup()
        Configurator = get_model("ProductConfigurator")
        ProductVariant = get_model("ProductVariant")
        order = await self._order()

        async def add_red():
            defaults = await Configurator._default_get(
                {**self._pricing_ctx(order), "default_product": self.product.id}
            )
            rows = await self._inputs(
                defaults,
                {self.color.id: self.red.id, self.gift.id: self.gift_yes.id, self.eng.id: self.eng_val.id},
                custom={self.eng_val.id: "Hi"},
            )
            wiz = await Configurator.new(
                {**self._pricing(order), "product": self.product.id, "quantity": 1, "config_lines": rows}
            )
            return await wiz.action_add()

        await add_red()
        red_variants = await ProductVariant.filter(product=self.product.id).include_archived().all()
        red_count = 0
        for v in red_variants:
            await v.fetch_related("attribute_values")
            if frozenset(av.id for av in v.attribute_values) == frozenset([self.red.id]):
                red_count += 1
        self.assertEqual(red_count, 1)

        await add_red()  # same combo again → reuse, not a new variant
        red_variants = await ProductVariant.filter(product=self.product.id).include_archived().all()
        red_count = 0
        for v in red_variants:
            await v.fetch_related("attribute_values")
            if frozenset(av.id for av in v.attribute_values) == frozenset([self.red.id]):
                red_count += 1
        self.assertEqual(red_count, 1)

    async def test_reconfigure_updates_same_line(self):
        await self._setup()
        SaleOrder = get_model("SaleOrder")
        order = await self._order()

        line = await self._configure(
            order,
            {self.color.id: self.red.id, self.gift.id: self.gift_yes.id, self.eng.id: self.eng_val.id},
            custom={self.eng_val.id: "Hi"},
        )

        # Reopen for that line; it pre-selects the prior choices, then switch to Blue (free).
        line = await self._configure(
            order,
            {self.color.id: self.blue.id, self.gift.id: self.gift_yes.id, self.eng.id: self.eng_val.id},
            custom={self.eng_val.id: "Hi"},
            line=line,
        )

        order = await SaleOrder.filter(id=order.id).first()
        await order.fetch_related("lines")
        prod_lines = [l for l in order.lines if l.display_type == "Product"]
        self.assertEqual(len(prod_lines), 1)
        line = prod_lines[0]
        await line.fetch_related("product_variant", "product_variant__attribute_values")
        self.assertEqual(
            frozenset(av.id for av in line.product_variant.attribute_values), frozenset([self.blue.id])
        )
        # Surcharge stays 3 (Blue is free, Gift 3).
        self.assertEqual(line.option_price_extra, 3.0)

    async def test_deferred_product_materializes_variant_on_order(self):
        """A product whose combination space exceeds EAGER_VARIANT_LIMIT pre-generates no
        variants, yet ordering a specific combination through the configurator materializes
        that variant onto the line — the lazy floor, end to end (not just via the resolver)."""
        Contact = get_model("Contact")
        Product = get_model("Product")
        ProductAttribute = get_model("ProductAttribute")
        ProductAttributeValue = get_model("ProductAttributeValue")
        Line = get_model("ProductTemplateAttributeLine")
        Configurator = get_model("ProductConfigurator")
        ProductVariant = get_model("ProductVariant")
        SaleOrder = get_model("SaleOrder")

        customer = await Contact.create(name="Deferred Customer", is_customer=True)
        color = await ProductAttribute.create(name="BigColour", default_create_variant="Always")
        vals = [await ProductAttributeValue.create(attribute=color, name=f"C{i}") for i in range(3)]
        product = await Product.create(
            name="Deferred Tee", track_inventory=False, sale_price=20.0,
            sale_allowed=True, has_variants=True,
        )

        original = Product.EAGER_VARIANT_LIMIT
        Product.EAGER_VARIANT_LIMIT = 2  # 3 combos > cap → defer eager generation
        try:
            await Line.create(product=product, attribute=color, value_ids=[["link", v.id] for v in vals])
            product = await Product.filter(id=product.id).first()

            # Deferred: nothing with attribute values was pre-generated.
            variants = (
                await ProductVariant.filter(product=product.id)
                .include_archived().prefetch_related("attribute_values").all()
            )
            self.assertEqual([v for v in variants if v.attribute_values], [])

            # Order the C0 combination through the configurator wizard.
            order = await SaleOrder.create(contact=customer)
            defaults = await Configurator._default_get(
                {**self._pricing_ctx(order), "default_product": product.id}
            )
            rows = []
            for cl in defaults["config_lines"]:
                await cl.fetch_related("attribute", "attribute_line")
                rows.append(
                    {"attribute": cl.attribute.id, "attribute_line": cl.attribute_line.id, "value": vals[0].id}
                )
            wiz = await Configurator.new(
                {**self._pricing(order), "product": product.id, "quantity": 1, "config_lines": rows}
            )
            result = await wiz.action_add()
            self.assertEqual(result["type"], "close")

            # The C0 variant was materialized on demand and is what the drawer answered with.
            answered = await ProductVariant.filter(
                id=result["values"]["product_variant"]["id"]
            ).prefetch_related("attribute_values").first()
            self.assertEqual(
                frozenset(av.id for av in answered.attribute_values), frozenset([vals[0].id])
            )
            # Exactly one attribute-bearing variant exists — only the ordered combo, not all three.
            variants = (
                await ProductVariant.filter(product=product.id)
                .include_archived().prefetch_related("attribute_values").all()
            )
            materialized = [v for v in variants if v.attribute_values]
            self.assertEqual(len(materialized), 1)
            self.assertEqual(
                frozenset(av.id for av in materialized[0].attribute_values), frozenset([vals[0].id])
            )
        finally:
            Product.EAGER_VARIANT_LIMIT = original

    async def test_missing_choice_is_rejected(self):
        await self._setup()
        Configurator = get_model("ProductConfigurator")
        order = await self._order()
        defaults = await Configurator._default_get(
            {**self._pricing_ctx(order), "default_product": self.product.id}
        )
        # Leave Colour unpicked.
        rows = await self._inputs(
            defaults,
            {self.gift.id: self.gift_yes.id, self.eng.id: self.eng_val.id},
            custom={self.eng_val.id: "Hi"},
        )
        wiz = await Configurator.new(
            {**self._pricing(order), "product": self.product.id, "quantity": 1, "config_lines": rows}
        )
        with self.assertRaises(UserError):
            await wiz.action_add()

    async def test_blank_custom_text_is_rejected(self):
        await self._setup()
        Configurator = get_model("ProductConfigurator")
        order = await self._order()
        defaults = await Configurator._default_get(
            {**self._pricing_ctx(order), "default_product": self.product.id}
        )
        rows = await self._inputs(
            defaults,
            {self.color.id: self.red.id, self.gift.id: self.gift_yes.id, self.eng.id: self.eng_val.id},
            custom={self.eng_val.id: "   "},  # whitespace only
        )
        wiz = await Configurator.new(
            {**self._pricing(order), "product": self.product.id, "quantity": 1, "config_lines": rows}
        )
        with self.assertRaises(UserError):
            await wiz.action_add()

    async def test_variant_defining_surcharge_is_not_counted_twice(self):
        """The saved line's unit price must equal base + each chosen surcharge ONCE.

        A variant's list price already includes its own attribute values' surcharges, so
        adding every chosen value on top counted the variant-defining ones a second time.
        Fixture: base 20 + Red 5 (Dynamic, variant-defining) + Gift 3 (Never) = 28.
        """
        await self._setup()
        Configurator = get_model("ProductConfigurator")
        SaleOrderLine = get_model("SaleOrderLine")
        order = await self._order()

        defaults = await Configurator._default_get(
            {**self._pricing_ctx(order), "default_product": self.product.id}
        )
        rows = await self._inputs(
            defaults,
            {self.color.id: self.red.id, self.gift.id: self.gift_yes.id, self.eng.id: self.eng_val.id},
            custom={self.eng_val.id: "Hi"},
        )
        wiz = await Configurator.new(
            {**self._pricing(order), "product": self.product.id, "quantity": 1, "config_lines": rows}
        )
        # What the drawer showed the user while they were choosing.
        await wiz.hydrate_calculated_fields(only_fields={"unit_price"})
        preview = wiz.unit_price

        line = await self._configure(
            order,
            {self.color.id: self.red.id, self.gift.id: self.gift_yes.id, self.eng.id: self.eng_val.id},
            custom={self.eng_val.id: "Hi"},
        )
        self.assertEqual(line.unit_price, 28.0)
        # Only the Never-mode values ride on the line; Red is already in the variant price.
        self.assertEqual(line.option_price_extra, 3.0)
        # The preview and the priced line agree — and now they are two INDEPENDENT
        # computations (the drawer's own, and the line's ordinary pricing) rather than one
        # function called twice, so this is a real check that they cannot drift.
        self.assertEqual(preview, line.unit_price)

    async def test_preview_matches_save_under_a_pricelist_rule(self):
        """A Dynamic combination nobody has ordered has no variant row for the pricelist to
        price, and the preview must not create one. The combination's list price is passed
        to the pricelist instead, so the discount applies to the same number both times.

        Base 20 + Red 5 = 25 list, 10% off = 22.50, + Gift 3 (Never, outside the pricelist)
        = 25.50 — before the variant exists and after it is created.
        """
        await self._setup()
        Configurator = get_model("ProductConfigurator")
        PricelistItem = get_model("PricelistItem")
        SaleOrderLine = get_model("SaleOrderLine")

        order = await self._order()
        await order.fetch_related("pricelist")
        self.assertIsNotNone(order.pricelist, "fixture order must carry a pricelist")
        await PricelistItem.create(
            pricelist=order.pricelist.id,
            applied_on="Product",
            product=self.product.id,
            rule_type="Discount",
            discount_pct=10.0,
        )

        defaults = await Configurator._default_get(
            {**self._pricing_ctx(order), "default_product": self.product.id}
        )
        rows = await self._inputs(
            defaults,
            {self.color.id: self.red.id, self.gift.id: self.gift_yes.id, self.eng.id: self.eng_val.id},
            custom={self.eng_val.id: "Hi"},
        )
        wiz = await Configurator.new(
            {**self._pricing(order), "product": self.product.id, "quantity": 1, "config_lines": rows}
        )
        # No variant for this combination yet — the preview must still see the discount.
        variant, _, _ = await self.product.find_variant([self.red, self.gift_yes, self.eng_val])
        self.assertIsNone(variant)

        await wiz.hydrate_calculated_fields(only_fields={"unit_price"})
        preview = wiz.unit_price

        line = await self._configure(
            order,
            {self.color.id: self.red.id, self.gift.id: self.gift_yes.id, self.eng.id: self.eng_val.id},
            custom={self.eng_val.id: "Hi"},
        )
        self.assertEqual(line.unit_price, 25.5)
        self.assertEqual(preview, 25.5)

    async def test_quantity_break_is_reflected_in_the_preview(self):
        """The pricelist prices on quantity, so the preview must too — a price computed at
        qty 1 would misreport a line of 10."""
        await self._setup()
        Configurator = get_model("ProductConfigurator")
        PricelistItem = get_model("PricelistItem")
        SaleOrderLine = get_model("SaleOrderLine")

        order = await self._order()
        await order.fetch_related("pricelist")
        await PricelistItem.create(
            pricelist=order.pricelist.id,
            applied_on="Product",
            product=self.product.id,
            rule_type="Discount",
            discount_pct=20.0,
            min_quantity=10.0,
        )

        defaults = await Configurator._default_get(
            {**self._pricing_ctx(order), "default_product": self.product.id}
        )
        rows = await self._inputs(
            defaults,
            {self.color.id: self.red.id, self.gift.id: self.gift_yes.id, self.eng.id: self.eng_val.id},
            custom={self.eng_val.id: "Hi"},
        )
        wiz = await Configurator.new(
            {**self._pricing(order), "product": self.product.id, "quantity": 10, "config_lines": rows}
        )
        await wiz.hydrate_calculated_fields(only_fields={"unit_price"})
        # 25 list, 20% off at qty 10 = 20.00, + Gift 3 = 23.00.
        self.assertEqual(wiz.unit_price, 23.0)

        line = await self._configure(
            order,
            {self.color.id: self.red.id, self.gift.id: self.gift_yes.id, self.eng.id: self.eng_val.id},
            custom={self.eng_val.id: "Hi"},
            quantity=10,
        )
        self.assertEqual(line.unit_price, 23.0)

    async def test_selection_schema_describes_each_attribute(self):
        """The payload the selection surface draws itself from."""
        await self._setup()
        Configurator = get_model("ProductConfigurator")
        order = await self._order()
        defaults = await Configurator._default_get(
            {**self._pricing_ctx(order), "default_product": self.product.id}
        )
        wiz = await Configurator.new(
            {**self._pricing(order), "product": self.product.id, "quantity": 1,
             "config_lines": await self._inputs(defaults, {})}
        )
        await wiz.hydrate_calculated_fields(only_fields={"selection_schema"})
        groups = wiz.selection_schema["groups"]

        self.assertEqual(len(groups), 3)
        by_name = {g["name"]: g for g in groups}
        colour = by_name["Colour"]
        # How the attribute wants to be shown travels with it.
        self.assertEqual(colour["displayType"], "Radio")
        self.assertEqual({v["name"] for v in colour["values"]}, {"Red", "Blue"})
        # Nothing chosen yet, and with no rules everything is reachable.
        self.assertIsNone(colour["selected"])
        self.assertTrue(all(v["available"] for v in colour["values"]))
        # The custom-text option is flagged so its input can be revealed.
        engraving = by_name["Engraving"]
        self.assertTrue(any(v["isCustom"] for v in engraving["values"]))

    async def test_selection_schema_marks_unreachable_options(self):
        """A configuration rule reaches the surface as availability, not as an error."""
        await self._setup()
        Configurator = get_model("ProductConfigurator")
        Rule = get_model("ProductConfigurationRule")
        order = await self._order()

        # Red forbids the gift box.
        await Rule.create(
            product=self.product.id, rule_type="Forbids",
            condition_values=[["link", self.red.id]],
            target_values=[["link", self.gift_yes.id]],
        )

        defaults = await Configurator._default_get(
            {**self._pricing_ctx(order), "default_product": self.product.id}
        )
        wiz = await Configurator.new(
            {**self._pricing(order), "product": self.product.id, "quantity": 1,
             "config_lines": await self._inputs(defaults, {self.color.id: self.red.id})}
        )
        await wiz.hydrate_calculated_fields(only_fields={"selection_schema"})
        groups = {g["name"]: g for g in wiz.selection_schema["groups"]}

        gift = {v["name"]: v for v in groups["Gift Wrap"]["values"]}
        self.assertFalse(gift["Gift Box"]["available"], "forbidden option must be greyed out")

    async def test_is_complete_gates_the_submit(self):
        await self._setup()
        Configurator = get_model("ProductConfigurator")
        order = await self._order()
        defaults = await Configurator._default_get(
            {**self._pricing_ctx(order), "default_product": self.product.id}
        )

        # Nothing chosen.
        wiz = await Configurator.new(
            {**self._pricing(order), "product": self.product.id, "quantity": 1,
             "config_lines": await self._inputs(defaults, {})}
        )
        await wiz.hydrate_calculated_fields(only_fields={"is_complete"})
        self.assertFalse(wiz.is_complete)

        # Everything chosen, but the custom engraving has no text yet.
        wiz = await Configurator.new(
            {**self._pricing(order), "product": self.product.id, "quantity": 1,
             "config_lines": await self._inputs(
                 defaults,
                 {self.color.id: self.red.id, self.gift.id: self.gift_yes.id,
                  self.eng.id: self.eng_val.id},
             )}
        )
        await wiz.hydrate_calculated_fields(only_fields={"is_complete"})
        self.assertFalse(wiz.is_complete, "a custom option with no text is not complete")

        # And with the text filled in.
        wiz = await Configurator.new(
            {**self._pricing(order), "product": self.product.id, "quantity": 1,
             "config_lines": await self._inputs(
                 defaults,
                 {self.color.id: self.red.id, self.gift.id: self.gift_yes.id,
                  self.eng.id: self.eng_val.id},
                 custom={self.eng_val.id: "Hi"},
             )}
        )
        await wiz.hydrate_calculated_fields(only_fields={"is_complete"})
        self.assertTrue(wiz.is_complete)

    async def test_selection_schema_rows_are_writable(self):
        """Each group must name the row its answer is written into. Without a rowIndex the
        surface has nothing to write to and every click is a no-op."""
        await self._setup()
        Configurator = get_model("ProductConfigurator")
        order = await self._order()
        defaults = await Configurator._default_get(
            {**self._pricing_ctx(order), "default_product": self.product.id}
        )
        wiz = await Configurator.new(
            {**self._pricing(order), "product": self.product.id, "quantity": 1,
             "config_lines": await self._inputs(defaults, {})}
        )
        await wiz.hydrate_calculated_fields(only_fields={"selection_schema"})
        groups = wiz.selection_schema["groups"]
        for group in groups:
            self.assertIsNotNone(
                group["rowIndex"], f"group {group['name']!r} has no row to write into"
            )

    async def test_stripped_rows_are_attributed_by_position(self):
        """A child row must round-trip with the fields that identify it.

        Serialization is path-aware: a relation returns {id, name} unless a path beneath it
        was requested. The wizard never sent its view's field list, so when picking a
        product delivered fresh config_lines they arrived stripped of `attribute_line` — and
        the client posted those back. The server then had no way to attribute an answer to
        an attribute, so every choice read as unselected and the previous one vanished.
        """
        await self._setup()
        Configurator = get_model("ProductConfigurator")
        order = await self._order()
        defaults = await Configurator._default_get(
            {**self._pricing_ctx(order), "default_product": self.product.id}
        )
        full_rows = await self._inputs(defaults, {self.color.id: self.red.id})

        # What the client posts back after a STRIPPED round trip: the answer, but nothing
        # saying which attribute it answers.
        stripped = [{k: v for k, v in row.items() if k != "attribute_line"} for row in full_rows]
        wiz = await Configurator.new(
            {**self._pricing(order), "product": self.product.id, "quantity": 1,
             "config_lines": stripped}, False,
        )
        await wiz.hydrate_calculated_fields(only_fields={"selection_schema"})
        selected = [g["selected"] for g in wiz.selection_schema["groups"]]
        self.assertIn(
            self.red.id, selected,
            "a row stripped of attribute_line must still be attributed by its position",
        )

        # With the row intact — which is what supplying the view's field list restores —
        # the same answer is attributed correctly.
        wiz = await Configurator.new(
            {**self._pricing(order), "product": self.product.id, "quantity": 1,
             "config_lines": full_rows}, False,
        )
        await wiz.hydrate_calculated_fields(only_fields={"selection_schema"})
        selected = [g["selected"] for g in wiz.selection_schema["groups"]]
        self.assertIn(self.red.id, selected)

    async def test_wizard_view_publishes_its_nested_field_paths(self):
        """The wizard meta must expose the field list its view composes to.

        It was computed and discarded, leaving the wizard the only caller of the UI-effect
        endpoint unable to say which fields it uses — which is what stripped its child rows.
        The nested paths come from the relation's embedded view, so this also guards against
        that `view:` being removed as "unused" (it is not rendered, but it is load-bearing).
        """
        from fullfinity.engine.action_builder import process_views, resolve_inheritance

        UiView = get_model("UiView")
        view = await UiView.filter(
            model="ProductConfigurator", type="Wizard", inherited_view__isnull=True
        ).first()
        self.assertIsNotNone(view, "the configurator wizard view must exist")

        resolved = await resolve_inheritance(view)
        _arch, fields = await process_views(
            resolved.arch, view_model="ProductConfigurator", view_type=resolved.type
        )
        for path in ("config_lines", "config_lines__value", "config_lines__attribute_line"):
            self.assertIn(path, fields, f"{path} missing — child rows will serialize stripped")

    async def test_line_description_reads_like_every_other_line(self):
        """A configured line must carry the same [SKU] Name identity as an ordinary one,
        with its variant values named once and its line-only options appended.

        The line builds this itself now, from the values it holds — so an option added by
        any route is named, and the drawer has nothing to remember to pass along.
        """
        await self._setup()
        order = await self._order()

        line = await self._configure(
            order, {self.color.id: self.red.id, self.gift.id: self.gift_yes.id, self.eng.id: self.eng_val.id},
            custom={self.eng_val.id: "Happy Birthday"},
        )

        # Same identity an ordinary line gets (SaleOrderLine.compose_description).
        self.assertTrue(
            line.description.startswith("["),
            f"expected a [SKU] prefix, got {line.description!r}",
        )
        self.assertIn(self.product.default_code, line.description)
        # The variant-defining value appears exactly once, not twice.
        self.assertEqual(line.description.count("Red"), 1, line.description)
        # Line-only options and the custom text are appended.
        self.assertIn("Gift Box", line.description)
        self.assertIn("Happy Birthday", line.description)
        # One parenthesised group, not two.
        self.assertEqual(line.description.count("("), 1, line.description)

    async def test_sales_description_extends_the_identity(self):
        """A sales description is added to the line, not swapped in for it.

        It used to replace the description outright, so setting one cost the line its SKU
        and name — the document described the goods without ever naming them.
        """
        await self._setup()
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        SaleOrderLine = get_model("SaleOrderLine")

        product = await Product.create(
            name="Described Widget", default_code="DESC01", track_inventory=False,
            sale_allowed=True, sale_price=10.0,
            sale_description="Hand-finished. Ships in 3 days.",
        )
        variant = await ProductVariant.filter(product=product.id).first()
        order = await self._order()
        # Created with no description: the line describes itself, as on every path.
        line = await SaleOrderLine.create(
            order=order.id, display_type="Product", product_variant=variant.id, quantity=1,
        )
        line = await SaleOrderLine.filter(id=line[0].id).first()

        first, _, rest = line.description.partition("\n")
        self.assertIn("DESC01", first, f"identity must lead: {line.description!r}")
        self.assertIn("Described Widget", first)
        self.assertEqual(rest, "Hand-finished. Ships in 3 days.")

    async def test_configured_line_gets_what_an_ordinary_line_gets(self):
        """UoM, taxes and cost must be SAVED, not merely computed in memory.

        These used to be filled in by the wizard, by hand, because a line it created
        server-side never ran the form effect that fills them — and a missed one shipped a
        line with no unit of measure at all. They are now the LINE's own work, so there is
        no second implementation to fall behind.
        """
        await self._setup()
        order = await self._order()

        line = await self._configure(
            order, {self.color.id: self.red.id, self.gift.id: self.gift_yes.id, self.eng.id: self.eng_val.id},
            custom={self.eng_val.id: "Hi"},
        )

        # Re-read from the database: anything left only in memory is gone by now.
        line = await get_model("SaleOrderLine").filter(id=line.id).first()
        await line.fetch_related("uom")
        self.assertIsNotNone(line.uom, "the line must carry a unit of measure")
        self.assertEqual(line.uom.id, self.product.uom_id)
        self.assertGreater(line.unit_price, 0.0, "the line must be priced")
        # And the options survived alongside them.
        self.assertIn("Gift Box", line.description)

    async def _pick_product(self, order, product):
        """Pick a product on a fresh line, the way the grid does, and report both what the
        effect filled in and what (if anything) it asked the client to open."""
        SaleOrderLine = get_model("SaleOrderLine")
        row = await SaleOrderLine.new(
            {"order": order, "display_type": "Product", "product": product.id},
            init_mode=False,
        )
        token = ui_action_ctx.set(None)
        try:
            row, _changed = await row.trigger_ui_effects("product")
            return row, ui_action_ctx.get()
        finally:
            ui_action_ctx.reset(token)

    async def test_picking_a_configurable_product_asks_which_one(self):
        """Picking the product answers nothing when it comes in several forms.

        No recomputation can decide Red or Blue on the buyer's behalf, so the effect asks
        for the configurator instead of guessing — and leaves the variant unset until the
        answer comes back, rather than filling in an arbitrary one.
        """
        await self._setup()
        order = await self._order()

        row, action = await self._pick_product(order, self.product)

        self.assertIsNotNone(action, "a product with a choice outstanding must open the drawer")
        self.assertEqual(action["type"], "wizard")
        self.assertEqual(action["model"], "ProductConfigurator")
        # The answers come back to the row being typed, not to a line written behind it.
        self.assertEqual(action["target"], "row")
        # …and the row re-derives from the variant once they land. Without naming a field
        # here the line keeps the answers and derives nothing from them — no description
        # (so it cannot even save), no unit of measure, no taxes, no price. It must name a
        # field this model actually reacts to, or the re-derivation is a no-op.
        SaleOrderLine = get_model("SaleOrderLine")
        self.assertEqual(action["derive_from"], "product_variant")
        self.assertIn(
            action["derive_from"],
            {e["dependency"] for e in SaleOrderLine._ui_effect_fields},
            "derive_from must name a field the line has an effect on",
        )
        self.assertEqual(action["ctx"]["default_product"], self.product.id)
        # The pricing context travels, not the order — the order may not exist yet.
        self.assertEqual(action["ctx"]["default_pricelist"], order.pricelist_id)
        self.assertEqual(action["ctx"]["default_contact"], order.contact_id)
        self.assertFalse(row.product_variant, "nothing may be guessed for the buyer")

    async def test_picking_a_simple_product_needs_no_drawer(self):
        """One form, nothing to ask — putting a configurator in front of that is friction.

        The line resolves to the product's only variant and fills itself in, exactly as
        picking a variant used to.
        """
        await self._setup()
        Product = get_model("Product")
        order = await self._order()
        simple = await Product.create(
            name="Plain Mug", default_code="MUG01", track_inventory=False,
            sale_allowed=True, sale_price=9.0,
        )

        row, action = await self._pick_product(order, simple)

        self.assertIsNone(action, "a product with one form must not open a drawer")
        await row.fetch_related("product_variant", "product_variant__product")
        self.assertIsNotNone(row.product_variant)
        self.assertEqual(row.product_variant.product.id, simple.id)
        self.assertIn("MUG01", row.description)
        self.assertEqual(row.unit_price, 9.0)

    async def test_clearing_the_product_clears_what_it_derived(self):
        """An emptied picker beside a priced, taxed line describing the product that was
        just removed is what saves and what the customer reads."""
        await self._setup()
        Product = get_model("Product")
        SaleOrderLine = get_model("SaleOrderLine")
        order = await self._order()
        simple = await Product.create(
            name="Plain Mug 2", default_code="MUG02", track_inventory=False,
            sale_allowed=True, sale_price=9.0,
        )
        row, _ = await self._pick_product(order, simple)

        row.product = None
        row, _changed = await row.trigger_ui_effects("product")

        self.assertFalse(row.product_variant)
        self.assertEqual(row.description, "")
        self.assertEqual(row.unit_price, 0.0)
        self.assertEqual(row.option_price_extra, 0.0)

    async def test_a_variant_set_without_the_picker_still_names_its_product(self):
        """Imports, the API, quote templates and duplicated orders all supply the variant.

        The Product column is the first thing a reader scans, so a line that arrived by one
        of those routes must not show it blank.
        """
        await self._setup()
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        SaleOrderLine = get_model("SaleOrderLine")
        order = await self._order()
        simple = await Product.create(
            name="Imported Mug", default_code="MUG03", track_inventory=False,
            sale_allowed=True, sale_price=9.0,
        )
        variant = await ProductVariant.filter(product=simple.id).first()

        created = await SaleOrderLine.create(
            order=order.id, display_type="Product", product_variant=variant.id,
            description="Imported Mug", quantity=1, unit_price=9.0,
        )
        line = await SaleOrderLine.filter(id=created[0].id).first()
        await line.fetch_related("product")
        self.assertIsNotNone(line.product, "the line must name its product")
        self.assertEqual(line.product.id, simple.id)

    async def test_picking_a_variant_directly_is_not_second_guessed(self):
        """The Variant column is the other way in — for a seller who knows the combination.

        Picking one fills the Product in from it, and that fill must not read as "the user
        chose a product" and re-open the configurator over an answer already given. The
        re-open would clear the very variant that triggered it.
        """
        await self._setup()
        SaleOrderLine = get_model("SaleOrderLine")
        ProductVariant = get_model("ProductVariant")
        order = await self._order()

        # A real combination of the configurable product.
        variant, _, _ = await self.product.get_or_create_variant([self.red])

        row = await SaleOrderLine.new(
            {"order": order, "display_type": "Product", "product_variant": variant.id},
            init_mode=False,
        )
        tok = ui_action_ctx.set(None)
        try:
            row, _changed = await row.trigger_ui_effects("product_variant")
            action = ui_action_ctx.get()
        finally:
            ui_action_ctx.reset(tok)

        self.assertIsNone(action, "a variant picked outright answers the question")
        await row.fetch_related("product")
        self.assertEqual(row.product.id, self.product.id, "the product follows the variant")
        await row.fetch_related("product_variant")
        self.assertEqual(row.product_variant.id, variant.id, "the variant must survive")
        self.assertTrue(row.description, "the line must still derive its description")

    async def test_an_unresolved_line_is_refused_by_name(self):
        """Abandoning the configurator leaves a product with no variant.

        That line must not save — it has no SKU and no price — and the refusal must name
        what is actually missing. It used to be refused for "Description is required",
        which points at a field the line derives rather than the choice it is waiting on.
        """
        await self._setup()
        SaleOrderLine = get_model("SaleOrderLine")
        order = await self._order()

        with self.assertRaises(Exception) as caught:
            await SaleOrderLine.create(
                order=order.id, display_type="Product", product=self.product.id, quantity=1,
            )
        message = str(caught.exception)
        self.assertIn("options", message.lower(), message)
        self.assertNotIn("description", message.lower(), message)

    async def test_a_product_line_with_nothing_on_it_is_refused(self):
        await self._setup()
        SaleOrderLine = get_model("SaleOrderLine")
        order = await self._order()

        with self.assertRaises(Exception) as caught:
            await SaleOrderLine.create(order=order.id, display_type="Product", quantity=1)
        self.assertIn("product", str(caught.exception).lower())

    async def test_a_section_needs_no_product_and_no_text(self):
        """Sections and notes carry their text in `description`. An untitled one is an
        empty divider, not an error — and neither carries a product."""
        await self._setup()
        SaleOrderLine = get_model("SaleOrderLine")
        order = await self._order()

        created = await SaleOrderLine.create(
            order=order.id, display_type="Section", quantity=0,
        )
        self.assertTrue(created[0].id)

    async def test_a_line_can_say_whether_it_still_has_options(self):
        """`is_configurable` exists so a VIEW can ask.

        The client's Q evaluator cannot walk a relation — `Q(product__configurable=True)`
        parses `configurable` as an operator, finds none, and answers False for every row
        without raising anything. So the Edit Configuration row action reads a flat field on
        the line instead, and this is that field.
        """
        await self._setup()
        Product = get_model("Product")
        SaleOrderLine = get_model("SaleOrderLine")
        order = await self._order()

        line = await self._configure(
            order,
            {self.color.id: self.red.id, self.gift.id: self.gift_yes.id, self.eng.id: self.eng_val.id},
            custom={self.eng_val.id: "Hi"},
        )
        line = await SaleOrderLine.filter(id=line.id).first()
        self.assertTrue(line.is_configurable, "a configured line must offer to be reconfigured")

        simple = await Product.create(
            name="Plain Mug 4", default_code="MUG04", track_inventory=False,
            sale_allowed=True, sale_price=9.0,
        )
        row, _action = await self._pick_product(order, simple)
        plain = await self._save(order, row)
        plain = await SaleOrderLine.filter(id=plain.id).first()
        self.assertFalse(plain.is_configurable, "a product with one form has nothing to edit")

    async def test_reconfigure_answers_back_into_the_row(self):
        """Edit Configuration returns the answers to the line that asked, not a reload.

        Reloading the document to show one reconfigured line discards every other line still
        being typed into the grid — which is the whole reason the drawer stopped writing
        records of its own.
        """
        await self._setup()
        order = await self._order()
        line = await self._configure(
            order,
            {self.color.id: self.red.id, self.gift.id: self.gift_yes.id, self.eng.id: self.eng_val.id},
            custom={self.eng_val.id: "Hi"},
        )

        result = await self._reask(order, line)
        self.assertEqual(result["type"], "wizard")
        self.assertEqual(result["target"], "row")
        self.assertEqual(result["derive_from"], "product_variant")
        self.assertEqual(result["ctx"]["default_product"], self.product.id)
        self.assertEqual(
            set(result["ctx"]["default_values"]),
            {self.red.id, self.gift_yes.id, self.eng_val.id},
            "the drawer is handed every answer the line holds",
        )
        self.assertEqual(result["ctx"]["default_custom_values"], {str(self.eng_val.id): "Hi"})


class TestReconfigureOpensOnTheExistingChoices(TestProductConfigurator):
    """Editing a configuration must show what was chosen, not a blank form.

    The seeding itself was never broken — `_default_get` has always returned the rows
    pre-selected. What the DRAWER receives is built one step further on
    (`Model.new(init_mode=True)` then serialize), and materializing a wizard runs the
    effects of every field its defaults set. `product` is one of those, so the grid was
    rebuilt from scratch on the way in and the answers were discarded before they ever
    reached the screen.

    Nothing raised, and every test that called `_default_get` directly passed — which is
    exactly why this is asserted at the level the client actually reads.
    """

    async def _configured_line(self):
        await self._setup()
        order = await self._order()
        answers = await self._answers(
            order,
            {self.color.id: self.red.id, self.gift.id: self.gift_yes.id,
             self.eng.id: self.eng_val.id},
            custom={self.eng_val.id: "For Dad"},
        )
        Line = get_model("SaleOrderLine")
        created = await Line.create(
            order=order[0].id, display_type="Product",
            product_variant=answers["product_variant"]["id"],
            description="Configured", quantity=1, unit_price=20.0,
            no_variant_values=[["link", [v["id"] for v in answers["no_variant_values"]]]],
            custom_values=answers.get("custom_values") or {},
        )
        return await Line.filter(id=created[0].id).first()

    async def _drawer_rows(self, line):
        """What the drawer is actually handed when it opens."""
        from fullfinity.engine.api.api import _get_wizard_metadata

        await line.fetch_related("order")
        meta = await _get_wizard_metadata(
            "ProductConfigurator", (await self._reask(line.order, line))["ctx"]
        )
        return meta["defaults"]["config_lines"]

    async def test_the_drawer_opens_on_the_choices_the_line_already_carries(self):
        line = await self._configured_line()
        rows = await self._drawer_rows(line)

        chosen = {
            r["attribute"]["name"]: (r.get("value") or {}).get("name")
            for r in rows
        }
        self.assertEqual(
            chosen,
            {"Colour": "Red", "Gift Wrap": "Gift Box", "Engraving": "Text"},
            "every question must open on the answer the line already holds",
        )

    async def test_the_typed_text_survives_too(self):
        line = await self._configured_line()
        rows = await self._drawer_rows(line)
        typed = [r.get("custom_value") for r in rows if r.get("custom_value")]
        self.assertEqual(typed, ["For Dad"])

    async def test_adding_a_NEW_line_still_opens_blank(self):
        """The other half: nothing is pre-answered when there is nothing to reconfigure."""
        await self._setup()
        from fullfinity.engine.api.api import _get_wizard_metadata

        meta = await _get_wizard_metadata(
            "ProductConfigurator", {"default_product": self.product.id}
        )
        rows = meta["defaults"]["config_lines"]
        self.assertEqual(len(rows), 3, "one row per configurable attribute")
        self.assertTrue(all(r.get("value") is None for r in rows), "nothing chosen yet")

    async def test_changing_the_product_still_rebuilds_the_grid(self):
        """The effect must still do its job — a different product asks different questions."""
        await self._setup()
        Product = get_model("Product")
        Attribute = get_model("ProductAttribute")
        Value = get_model("ProductAttributeValue")
        TemplateLine = get_model("ProductTemplateAttributeLine")

        other = await Product.create(name="Other Tee", track_inventory=False,
                                     sale_price=9.0, sale_allowed=True, has_variants=True)
        size = await Attribute.create(name="Size", default_create_variant="Always")
        small = await Value.create(attribute=size, name="S")
        await TemplateLine.create(product=other, attribute=size,
                                  value_ids=[["link", small.id]])
        other = await Product.filter(id=other.id).first()

        Configurator = get_model("ProductConfigurator")
        wiz = await Configurator.new({}, True, ctx={"default_product": self.product.id})
        self.assertEqual(len(wiz.config_lines or []), 3)

        wiz.product = other
        wiz, _changed = await wiz.trigger_ui_effects("product")
        rows = list(wiz.config_lines or [])
        self.assertEqual(len(rows), 1, "the new product's questions, not the old one's")
        await rows[0].fetch_related("attribute")
        self.assertEqual(rows[0].attribute.name, "Size")


class TestEditConfigurationFromThePicker(TestProductConfigurator):
    """Edit Configuration lives on the Product picker and re-runs the product's own effect.

    It used to be a row-menu button that read the STORED line — so an unsaved line had to
    be saved to reach it, which on a confirmed order raises the line's delivery for the very
    options about to change; it was hidden there altogether, and a line added after
    confirmation could not be reconfigured at all. Re-asking through the effect answers from
    the row as it is on screen, and is locked exactly when the product picker is.
    """

    async def test_a_line_added_to_a_confirmed_order_can_be_reconfigured(self):
        from fullfinity.engine.api.api import perform_ui_effect

        await self._setup()
        order = await self._order()
        await order.update(state="Confirmed")
        values = await self._answers(
            order,
            {self.color.id: self.red.id, self.gift.id: self.gift_yes.id, self.eng.id: self.eng_val.id},
            custom={self.eng_val.id: "Hi"},
        )
        out = await perform_ui_effect(
            _Request({
                "id": -1,
                "field_name": "product",
                "init_mode": False,
                "vals": {
                    "order": {"id": order.id},
                    "display_type": "Product",
                    "product": values["product"]["id"],
                    "product_variant": values["product_variant"]["id"],
                    "quantity": 4,
                    "custom_values": values["custom_values"],
                    "no_variant_values": [{"id": v["id"]} for v in values["no_variant_values"]],
                },
                "ctx": {"reask": "product"},
                "fields": ["product", "product_variant", "product_locked"],
            }),
            "SaleOrderLine",
        )
        action = out["_action"]
        self.assertEqual(action["type"], "wizard")
        self.assertEqual(action["target"], "row")
        self.assertEqual(
            set(action["ctx"]["default_values"]), {self.red.id, self.gift_yes.id, self.eng_val.id}
        )
        self.assertEqual(action["ctx"]["default_quantity"], 4)
        self.assertEqual(
            await get_model("SaleOrderLine").filter(order=order.id).count(), 0,
            "re-asking saves nothing",
        )

        # And the drawer opens on those answers.
        defaults = await get_model("ProductConfigurator")._default_get(action["ctx"])
        chosen = set()
        for cl in defaults["config_lines"]:
            await cl.fetch_related("value")
            if cl.value:
                chosen.add(cl.value.id)
        self.assertEqual(chosen, {self.red.id, self.gift_yes.id, self.eng_val.id})

    async def test_re_asking_changes_nothing_on_the_row(self):
        """Dismissing the drawer must leave the line exactly as it was."""
        await self._setup()
        order = await self._order()
        line = await self._configure(order, {self.color.id: self.red.id, self.gift.id: self.gift_yes.id,
                                             self.eng.id: self.eng_val.id}, custom={self.eng_val.id: "Hi"})
        await self._reask(order, line)
        changed = {k for k in self.last_reask_response if k not in ("_action",)}
        self.assertNotIn("product_variant", changed)
        self.assertNotIn("no_variant_values", changed)
        self.assertNotIn("description", changed)

    async def test_a_saved_draft_line_opens_on_its_UNSAVED_edits(self):
        """The row says Blue; the database still says Red. The drawer must say Blue."""
        await self._setup()
        order = await self._order()
        line = await self._configure(order, {self.color.id: self.red.id, self.gift.id: self.gift_yes.id,
                                             self.eng.id: self.eng_val.id}, custom={self.eng_val.id: "Hi"})
        blue = await self._answers(
            order, {self.color.id: self.blue.id, self.gift.id: self.gift_yes.id, self.eng.id: self.eng_val.id},
            custom={self.eng_val.id: "Hi"},
        )
        action = await self._reask(order, line, overrides={"product_variant": blue["product_variant"]["id"]})
        self.assertIn(self.blue.id, action["ctx"]["default_values"])
        self.assertNotIn(self.red.id, action["ctx"]["default_values"])

    async def test_product_locked_is_one_answer_for_screen_and_server(self):
        """Open on a quote; locked once saved on a confirmed order — and the write refused."""
        await self._setup()
        Line = get_model("SaleOrderLine")
        order = await self._order()
        line = await self._configure(order, {self.color.id: self.red.id, self.gift.id: self.gift_yes.id,
                                             self.eng.id: self.eng_val.id}, custom={self.eng_val.id: "Hi"})
        line = await Line.filter(id=line.id).first()
        self.assertFalse(line.product_locked, "a quote's line is open")

        blue = await self._answers(
            order, {self.color.id: self.blue.id, self.gift.id: self.gift_yes.id, self.eng.id: self.eng_val.id},
            custom={self.eng_val.id: "Hi"},
        )
        await line.update(product_variant=blue["product_variant"]["id"])  # allowed on a quote

        await order.update(state="Confirmed")
        line = await Line.filter(id=line.id).first()
        self.assertTrue(line.product_locked, "a saved line on a confirmed order is committed")
        red = await self._answers(
            order, {self.color.id: self.red.id, self.gift.id: self.gift_yes.id, self.eng.id: self.eng_val.id},
            custom={self.eng_val.id: "Hi"},
        )
        with self.assertRaises(UserError):
            await line.update(product_variant=red["product_variant"]["id"])
        # Writing the SAME product back is not a change.
        await line.update(product_variant=blue["product_variant"]["id"])

    async def test_the_views_lock_the_picker_on_that_answer(self):
        """Both line surfaces read `product_locked` — the grid and the line's own form."""
        UiView = get_model("UiView")
        for identifier in ("sale_order_line_list_view", "sale_order_line_form_view"):
            view = await UiView.filter(identifier=identifier).first()
            found = {}

            def walk(node):
                if isinstance(node, dict):
                    if node.get("type") == "field" and node.get("name") in ("product", "product_variant"):
                        found[node["name"]] = node.get("properties") or {}
                    for v in node.values():
                        walk(v)
                elif isinstance(node, list):
                    for v in node:
                        walk(v)

            walk(view.arch)
            for name in ("product", "product_variant"):
                self.assertEqual(found[name].get("readonly"), "Q(product_locked=True)", f"{identifier}.{name}")
            self.assertEqual(found["product"]["reask"]["label"], "Edit Configuration", identifier)

    async def test_a_reask_spec_with_a_typo_is_refused(self):
        from fullfinity.engine.view_prop_schema import validate_properties

        with self.assertRaises(UserError):
            validate_properties({"widget": "DataCombo", "reask": {"label": "Edit", "visble": "Q(x=1)"}})
        with self.assertRaises(UserError):
            validate_properties({"widget": "DataCombo", "reask": {"icon": "Sliders"}})
        self.assertEqual(
            validate_properties({"widget": "DataCombo", "reask": {"label": "Edit", "visible": "Q(x=1)"}}), []
        )



class TestTheDrawersCurrency(TestProductConfigurator):
    """The drawer's currency and pricing context.

    The preview's price is a Monetary, and without a currency it renders as a bare,
    unrounded number. It used to be read THROUGH the order, so a quotation that had never
    been saved — the first line of every new quote — gave the drawer no currency and priced
    its preview off the list price instead of the pricelist.
    """

    async def _foreign_pricelist(self):
        """A pricelist in a currency that is not the company's, so a fallback cannot pass."""
        # Three decimals, so a preview rounded the company's way is caught too.
        currency = await get_model("Currency").create(
            name="XTS", symbol="¤", rounding=0.001, position="Before"
        )
        # A rate is "1 unit = N of the company's currency": XTS at half, so the preview of a
        # product priced in the company's currency is exactly twice its list price.
        company = await get_user_company(None)
        await get_model("CurrencyRate").create(
            currency=currency.id, company=company.id, rate=0.5, date=date.today()
        )
        pricelist = await get_model("Pricelist").create(
            name="Foreign List", currency=currency, company=company.id
        )
        return pricelist, currency

    async def test_an_unsaved_quote_hands_the_drawer_its_pricelist_and_currency(self):
        from fullfinity.engine.api.api import perform_ui_effect

        await self._setup()
        pricelist, currency = await self._foreign_pricelist()
        out = await perform_ui_effect(
            _Request({
                "field_name": "product",
                "init_mode": False,
                "vals": {
                    # No id: the quotation exists only on screen.
                    "order": {
                        "contact": {"id": self.customer.id},
                        "pricelist": {"id": pricelist.id},
                        "date": date.today().isoformat(),
                    },
                    "display_type": "Product",
                    "product": self.product.id,
                    "quantity": 1,
                },
                "ctx": {},
                "fields": ["product", "product_variant", "unit_price"],
            }),
            "SaleOrderLine",
        )
        action = out.get("_action")
        self.assertIsNotNone(action, "picking a configurable product must open the drawer")
        self.assertEqual(action["model"], "ProductConfigurator")
        self.assertEqual(action["ctx"].get("default_pricelist"), pricelist.id)
        self.assertEqual(action["ctx"].get("default_contact"), self.customer.id)

        from fullfinity.engine.api.api import _get_wizard_metadata

        meta = await _get_wizard_metadata("ProductConfigurator", action["ctx"])
        self.assertEqual((meta["defaults"].get("currency") or {}).get("id"), currency.id)

    async def test_a_saved_order_gives_the_drawer_its_currency(self):
        await self._setup()
        pricelist, currency = await self._foreign_pricelist()
        order = await get_model("SaleOrder").create(contact=self.customer, pricelist=pricelist)
        defaults = await get_model("ProductConfigurator")._default_get(
            {**self._pricing_ctx(order), "default_product": self.product.id}
        )

        # The drawer rebuilt from what it submits, as `action_add` sees it.
        wiz = await get_model("ProductConfigurator").new(
            {"product": self.product.id, "pricelist": pricelist.id,
             "quantity": 1, "config_lines": await self._inputs(defaults, {})},
        )
        await wiz.fetch_related("currency")
        self.assertEqual(wiz.currency.id, currency.id)

    async def test_an_option_surcharge_is_shown_in_the_options_own_currency(self):
        """A surcharge is the attribute value's figure, held in ITS currency — not the order's."""
        await self._setup()
        pricelist, _foreign = await self._foreign_pricelist()
        order = await get_model("SaleOrder").create(contact=self.customer, pricelist=pricelist)
        defaults = await get_model("ProductConfigurator")._default_get(
            {**self._pricing_ctx(order), "default_product": self.product.id}
        )
        # The option in a currency of its own — neither the pricelist's nor the company's.
        option_currency = await get_model("Currency").create(
            name="XTO", symbol="¤", rounding=0.01, position="Before"
        )
        await self.red.update(currency=option_currency.id)
        rows = await self._inputs(defaults, {self.color.id: self.red.id})
        red_vals = next(r for r in rows if r.get("value") == self.red.id)
        # The row as picking Red rebuilds it — its `value` effect recalculates the currency.
        red_row = await get_model("ProductConfiguratorLine").new(red_vals)
        await red_row.fetch_related("currency")
        self.assertEqual(red_row.currency.id, option_currency.id)

        # Before an option is chosen there is no surcharge, and the company's currency stands in.
        blank_row = await get_model("ProductConfiguratorLine").new(
            {k: v for k, v in red_vals.items() if k != "value"}
        )
        await blank_row.fetch_related("currency")
        self.assertIsNotNone(blank_row.currency)

    async def test_the_drawer_opens_with_its_currency_in_the_payload(self):
        """Through the endpoint the browser opens it with — the serialized payload is what the
        Monetary reads its symbol and rounding from, not `_default_get`'s dict."""
        from fullfinity.engine.api.api import _get_wizard_metadata

        await self._setup()
        pricelist, currency = await self._foreign_pricelist()
        order = await get_model("SaleOrder").create(contact=self.customer, pricelist=pricelist)
        meta = await _get_wizard_metadata(
            "ProductConfigurator", {**self._pricing_ctx(order), "default_product": self.product.id}
        )
        self.assertEqual((meta["defaults"].get("currency") or {}).get("id"), currency.id)
        # Priced against the PRICELIST, in its currency — the 20.00 list price at twice —
        # not the bare list price an order-less drawer used to fall back to.
        self.assertAlmostEqual(meta["defaults"]["unit_price"], 40.0, places=3)
