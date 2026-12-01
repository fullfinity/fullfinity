# SPDX-License-Identifier: Apache-2.0
"""A configurable product rung up at the register.

The register sells offline, so the choice has to resolve without the server: an Always
value picks a variant that already exists, and a Never value defines no variant at all —
it and its typed text ride on the line. Only a Dynamic combination needs minting, and the
catalogue flags those so the grid can hide them while disconnected.

Run with:
    ./fullfinity-server -c config.yaml test --module pos
"""

import uuid

from fullfinity.engine.base import get_model

from fullfinity.modules.pos.tests.test_pos_cash_sale import PosTestBase


class TestPosConfigurableProduct(PosTestBase):
    async def _configurable(self):
        """A product with one Always attribute (picks the variant) and one Never option
        carrying a surcharge (rides on the line)."""
        Attribute = get_model("ProductAttribute")
        Value = get_model("ProductAttributeValue")
        Line = get_model("ProductTemplateAttributeLine")
        u = uuid.uuid4().hex[:6]

        finish = await Attribute.create(name=f"Finish {u}", default_create_variant="Always")
        oak = await Value.create(attribute=finish, name="Oak")
        ash = await Value.create(attribute=finish, name="Ash", price_extra=15.0)

        wrap = await Attribute.create(name=f"Gift Wrap {u}", default_create_variant="Never")
        boxed = await Value.create(attribute=wrap, name="Gift Box", price_extra=4.0)

        product = await self.Product.create(
            name=f"Configurable Shelf {u}", track_inventory=False, sale_price=60.0,
            sale_allowed=True, available_in_pos=True, has_variants=True,
        )
        await Line.create(product=product, attribute=finish, value_ids=[["link", oak.id], ["link", ash.id]])
        await Line.create(product=product, attribute=wrap, value_ids=[["link", boxed.id]])
        product = await self.Product.filter(id=product.id).first()
        return product, oak, ash, boxed

    async def test_a_never_option_rides_on_the_line(self):
        """No variant exists for "gift wrapped", and none needs to. The option is recorded
        on the line, named in its description and priced by its own surcharge."""
        product, oak, _ash, boxed = await self._configurable()
        register = await self._make_register()
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)
        sale = await self.PosSale.start(register, session)

        variant, _, _ = await product.get_or_create_variant([oak])
        line = await sale.add_line(variant, qty=1, no_variant_values=[boxed.id], custom_values={})

        line = await get_model("PosSaleLine").filter(id=line[0].id).first()
        await line.fetch_related("no_variant_values")
        self.assertEqual({v.id for v in line.no_variant_values}, {boxed.id})
        self.assertAlmostEqual(float(line.option_price_extra), 4.0, places=2)
        self.assertIn("Gift Box", line.description)
        # Priced here, so the surcharge is folded in: 60 base + 4 wrap.
        self.assertAlmostEqual(float(line.unit_price), 64.0, places=2)

    async def test_a_price_the_till_charged_is_not_re_surcharged(self):
        """The register prices offline and sends the figure the drawer was balanced
        against — options already in it. Adding them again bills the wrap twice, on a
        receipt the customer has already paid."""
        product, oak, _ash, boxed = await self._configurable()
        register = await self._make_register()
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)
        sale = await self.PosSale.start(register, session)

        variant, _, _ = await product.get_or_create_variant([oak])
        line = await sale.add_line(variant, qty=1, unit_price=64.0, no_variant_values=[boxed.id])

        line = await get_model("PosSaleLine").filter(id=line[0].id).first()
        self.assertAlmostEqual(float(line.unit_price), 64.0, places=2)
        # Still recorded, so the receipt and the reporting still name the option.
        self.assertAlmostEqual(float(line.option_price_extra), 4.0, places=2)

    async def test_custom_text_reaches_the_line(self):
        product, oak, _ash, boxed = await self._configurable()
        Value = get_model("ProductAttributeValue")
        await Value.filter(id=boxed.id).update(is_custom=True)
        register = await self._make_register()
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)
        sale = await self.PosSale.start(register, session)

        variant, _, _ = await product.get_or_create_variant([oak])
        line = await sale.add_line(
            variant, qty=1, no_variant_values=[boxed.id], custom_values={str(boxed.id): "For Dad"},
        )
        line = await get_model("PosSaleLine").filter(id=line[0].id).first()
        self.assertEqual(line.custom_values, {str(boxed.id): "For Dad"})
        # The typed text is what reads on the receipt, not the option's own name.
        self.assertIn("For Dad", line.description)

    async def test_the_catalogue_groups_variants_under_their_product(self):
        """The grid draws one tile per product, so every variant says which product it
        belongs to and which values define it — that is what lets the chooser resolve a
        selection with no connection."""
        product, oak, ash, _boxed = await self._configurable()
        await product.get_or_create_variant([oak])
        await product.get_or_create_variant([ash])
        register = await self._make_register()

        boot = await self.PosRegister.ui_bootstrap(register.id)
        entries = [p for p in boot["products"] if p.get("product_id") == product.id]
        self.assertGreaterEqual(len(entries), 2, "each combination is still its own entry")
        for entry in entries:
            self.assertIsInstance(entry["value_ids"], list)

        template = next(t for t in boot["product_templates"] if t["id"] == product.id)
        self.assertEqual(template["name"], product.name)
        modes = {g["name"].split()[0]: g["mode"] for g in template["attributes"]}
        self.assertEqual(modes["Finish"], "Always")
        self.assertEqual(modes["Gift"], "Never")
        # Nothing here has to be minted, so the till can sell it disconnected.
        self.assertFalse(template["needs_server"])

    async def test_a_dynamic_product_is_flagged_for_the_offline_grid(self):
        """A Dynamic combination may have no row yet, and minting one is a server act."""
        Attribute = get_model("ProductAttribute")
        Value = get_model("ProductAttributeValue")
        Line = get_model("ProductTemplateAttributeLine")
        u = uuid.uuid4().hex[:6]
        attr = await Attribute.create(name=f"Size {u}", default_create_variant="Dynamic")
        small = await Value.create(attribute=attr, name="S")
        large = await Value.create(attribute=attr, name="L")
        product = await self.Product.create(
            name=f"Made To Order {u}", track_inventory=False, sale_price=20.0,
            sale_allowed=True, available_in_pos=True, has_variants=True,
        )
        await Line.create(product=product, attribute=attr, value_ids=[["link", small.id], ["link", large.id]])
        product = await self.Product.filter(id=product.id).first()
        await product.get_or_create_variant([small])

        register = await self._make_register()
        boot = await self.PosRegister.ui_bootstrap(register.id)
        template = next(t for t in boot["product_templates"] if t["id"] == product.id)
        self.assertTrue(template["needs_server"], "a Dynamic product must be hidden offline")

    async def test_a_dynamic_combination_is_minted_on_demand(self):
        """The one thing a till cannot do for itself. Online, the register asks for the
        combination it could not find locally and gets a real variant back."""
        Attribute = get_model("ProductAttribute")
        Value = get_model("ProductAttributeValue")
        Line = get_model("ProductTemplateAttributeLine")
        Variant = get_model("ProductVariant")
        u = uuid.uuid4().hex[:6]
        attr = await Attribute.create(name=f"Colour {u}", default_create_variant="Dynamic")
        red = await Value.create(attribute=attr, name="Red", price_extra=2.0)
        blue = await Value.create(attribute=attr, name="Blue")
        product = await self.Product.create(
            name=f"Made To Order Bottle {u}", track_inventory=False, sale_price=24.0,
            sale_allowed=True, available_in_pos=True, has_variants=True,
        )
        await Line.create(product=product, attribute=attr, value_ids=[["link", red.id], ["link", blue.id]])
        product = await self.Product.filter(id=product.id).first()
        register = await self._make_register()

        before = len(await Variant.filter(product=product.id).include_archived().all())
        entry = await self.PosRegister.resolve_configuration(register.id, product.id, [red.id])

        self.assertTrue(entry["variant_id"], "a variant must come back")
        variant = await Variant.filter(id=entry["variant_id"]).prefetch_related("attribute_values").first()
        self.assertEqual({av.id for av in variant.attribute_values}, {red.id})
        after = len(await Variant.filter(product=product.id).include_archived().all())
        self.assertGreater(after, before, "the combination had no row and was materialised")
        # Base 24 + Red 2 — the same arithmetic the chooser previews before it asks.
        self.assertAlmostEqual(entry["price"], 26.0, places=2)

        # Asking again resolves to the SAME variant rather than minting a second.
        again = await self.PosRegister.resolve_configuration(register.id, product.id, [red.id])
        self.assertEqual(again["variant_id"], entry["variant_id"])

    async def test_configuration_rules_reach_the_register(self):
        """A rule the till cannot evaluate is a rule the till must be TOLD the answer to.

        The register sells offline and cannot run the rule search, so the permitted
        combinations are enumerated server-side and shipped — the same bargain the
        quantity breaks strike. Shipping the rules for the browser to re-evaluate would
        put a second implementation of them in front of the customer.
        """
        Attribute = get_model("ProductAttribute")
        Value = get_model("ProductAttributeValue")
        Line = get_model("ProductTemplateAttributeLine")
        Rule = get_model("ProductConfigurationRule")
        u = uuid.uuid4().hex[:6]

        colour = await Attribute.create(name=f"Shell {u}", default_create_variant="Always")
        red = await Value.create(attribute=colour, name="Red")
        blue = await Value.create(attribute=colour, name="Blue")
        size = await Attribute.create(name=f"Capacity {u}", default_create_variant="Always")
        small = await Value.create(attribute=size, name="500ml")
        large = await Value.create(attribute=size, name="1L")

        product = await self.Product.create(
            name=f"Ruled Bottle {u}", track_inventory=False, sale_price=10.0,
            sale_allowed=True, available_in_pos=True, has_variants=True,
        )
        await Line.create(product=product, attribute=colour, value_ids=[["link", red.id], ["link", blue.id]])
        await Line.create(product=product, attribute=size, value_ids=[["link", small.id], ["link", large.id]])
        product = await self.Product.filter(id=product.id).first()

        # Red is not made in 1L.
        await Rule.create(
            product=product.id, name="No large red", rule_type="Forbids",
            condition_values=[["link", red.id]], target_values=[["link", large.id]],
        )
        for combo in ([red, small], [blue, small], [blue, large]):
            await product.get_or_create_variant(combo)

        register = await self._make_register()
        boot = await self.PosRegister.ui_bootstrap(register.id)
        template = next(t for t in boot["product_templates"] if t["id"] == product.id)

        combos = [set(c) for c in template["combinations"]]
        self.assertIn({red.id, small.id}, combos)
        self.assertIn({blue.id, large.id}, combos)
        self.assertNotIn({red.id, large.id}, combos, "a prohibited combination must not be offered")

    async def test_the_server_refuses_a_prohibited_combination(self):
        """The shipped list is guidance; the refusal is still enforced where it always was."""
        Attribute = get_model("ProductAttribute")
        Value = get_model("ProductAttributeValue")
        Line = get_model("ProductTemplateAttributeLine")
        Rule = get_model("ProductConfigurationRule")
        u = uuid.uuid4().hex[:6]

        colour = await Attribute.create(name=f"Shell {u}", default_create_variant="Dynamic")
        red = await Value.create(attribute=colour, name="Red")
        size = await Attribute.create(name=f"Capacity {u}", default_create_variant="Dynamic")
        large = await Value.create(attribute=size, name="1L")
        product = await self.Product.create(
            name=f"Ruled MTO {u}", track_inventory=False, sale_price=10.0,
            sale_allowed=True, available_in_pos=True, has_variants=True,
        )
        await Line.create(product=product, attribute=colour, value_ids=[["link", red.id]])
        await Line.create(product=product, attribute=size, value_ids=[["link", large.id]])
        product = await self.Product.filter(id=product.id).first()
        await Rule.create(
            product=product.id, name="No large red", rule_type="Forbids",
            condition_values=[["link", red.id]], target_values=[["link", large.id]],
        )
        register = await self._make_register()

        with self.assertRaises(Exception):
            await self.PosRegister.resolve_configuration(register.id, product.id, [red.id, large.id])
