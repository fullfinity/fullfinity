# SPDX-License-Identifier: Apache-2.0
"""Configuration rules: which combinations of a product's options can actually be built.

Covers the three places a rule has to bite — resolving a chosen combination, deciding what
is still reachable while choosing, and generating variants — plus the two cases a table of
mutually-exclusive pairs cannot express: a requirement, and a condition of more than one
value.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class ConfigurationRuleTest(TestCase):
    async def _setup(self):
        Product = get_model("Product")
        Attribute = get_model("ProductAttribute")
        Value = get_model("ProductAttributeValue")
        Line = get_model("ProductTemplateAttributeLine")

        self.frame_attr = await Attribute.create(name="Frame", default_create_variant="Always")
        self.carbon = await Value.create(attribute=self.frame_attr, name="Carbon")
        self.steel = await Value.create(attribute=self.frame_attr, name="Steel")

        self.wheel_attr = await Attribute.create(name="Wheelset", default_create_variant="Always")
        self.light = await Value.create(attribute=self.wheel_attr, name="Lightweight")
        self.touring = await Value.create(attribute=self.wheel_attr, name="Touring")

        self.colour_attr = await Attribute.create(name="Colour", default_create_variant="Always")
        self.red = await Value.create(attribute=self.colour_attr, name="Red")
        self.black = await Value.create(attribute=self.colour_attr, name="Black")

        product = await Product.create(
            name="Configurable Bike", track_inventory=False, sale_price=1000.0,
            sale_allowed=True, has_variants=True,
        )
        await Line.create(product=product, attribute=self.frame_attr,
                          value_ids=[["link", self.carbon.id], ["link", self.steel.id]])
        await Line.create(product=product, attribute=self.wheel_attr,
                          value_ids=[["link", self.light.id], ["link", self.touring.id]])
        await Line.create(product=product, attribute=self.colour_attr,
                          value_ids=[["link", self.red.id], ["link", self.black.id]])
        self.product = await Product.filter(id=product.id).first()

    async def _rule(self, rule_type, when, then, name=None):
        Rule = get_model("ProductConfigurationRule")
        return await Rule.create(
            product=self.product.id,
            rule_type=rule_type,
            name=name,
            condition_values=[["link", v.id] for v in when],
            target_values=[["link", v.id] for v in then],
        )

    # -- evaluating a finished selection -----------------------------------------------

    async def test_forbids_rejects_the_named_pair(self):
        await self._setup()
        await self._rule("Forbids", [self.carbon], [self.touring])

        self.assertFalse(
            await self.product.is_combination_valid([self.carbon, self.touring, self.red])
        )
        self.assertTrue(
            await self.product.is_combination_valid([self.carbon, self.light, self.red])
        )
        self.assertTrue(
            await self.product.is_combination_valid([self.steel, self.touring, self.red])
        )

    async def test_requires_needs_one_of_the_targets(self):
        """The rule a table of exclusive pairs cannot state."""
        await self._setup()
        await self._rule("Requires", [self.carbon], [self.light])

        self.assertFalse(
            await self.product.is_combination_valid([self.carbon, self.touring, self.red])
        )
        self.assertTrue(
            await self.product.is_combination_valid([self.carbon, self.light, self.red])
        )
        # The condition is not met, so the requirement does not apply.
        self.assertTrue(
            await self.product.is_combination_valid([self.steel, self.touring, self.red])
        )

    async def test_condition_of_two_values(self):
        """Only when BOTH condition values are chosen — not either one alone."""
        await self._setup()
        await self._rule("Forbids", [self.carbon, self.light], [self.red])

        self.assertFalse(
            await self.product.is_combination_valid([self.carbon, self.light, self.red])
        )
        self.assertTrue(
            await self.product.is_combination_valid([self.carbon, self.touring, self.red])
        )
        self.assertTrue(
            await self.product.is_combination_valid([self.steel, self.light, self.red])
        )

    async def test_a_partial_selection_is_not_in_breach_of_requires(self):
        """Unfinished is not invalid — the required value may still be coming."""
        await self._setup()
        await self._rule("Requires", [self.carbon], [self.light])
        Rule = get_model("ProductConfigurationRule")
        rules = await Rule.load_for(self.product)

        # Carbon alone: the wheelset question has not been answered yet.
        self.assertTrue(
            Rule.completion_exists(
                rules, [[self.light.id, self.touring.id]], {self.carbon.id}
            )
        )

    # -- what is still reachable while choosing ----------------------------------------

    async def test_available_values_hides_what_leads_nowhere(self):
        await self._setup()
        await self._rule("Forbids", [self.carbon], [self.touring])
        lines = {l.attribute.id: l for l in await self.product.get_configurable_attribute_lines()}
        wheel_line = lines[self.wheel_attr.id]
        frame_line = lines[self.frame_attr.id]

        # Nothing chosen — every option is still reachable through some combination.
        available = await self.product.available_values()
        self.assertEqual(set(available[wheel_line.id]), {self.light.id, self.touring.id})

        # Carbon chosen — Touring can no longer be reached.
        available = await self.product.available_values({frame_line.id: self.carbon.id})
        self.assertEqual(available[wheel_line.id], [self.light.id])
        # An unrelated attribute is untouched.
        colour_line = lines[self.colour_attr.id]
        self.assertEqual(set(available[colour_line.id]), {self.red.id, self.black.id})

    async def test_available_values_reflects_requires_too(self):
        """A requirement narrows the OTHER attribute as soon as its condition is met."""
        await self._setup()
        await self._rule("Requires", [self.carbon], [self.light])
        lines = {l.attribute.id: l for l in await self.product.get_configurable_attribute_lines()}

        available = await self.product.available_values(
            {lines[self.frame_attr.id].id: self.carbon.id}
        )
        self.assertEqual(available[lines[self.wheel_attr.id].id], [self.light.id])

    async def test_no_rules_means_everything_is_available(self):
        await self._setup()
        lines = await self.product.get_configurable_attribute_lines()
        available = await self.product.available_values()
        for line in lines:
            self.assertEqual(len(available[line.id]), 2)

    # -- enforcement at the door -------------------------------------------------------

    async def test_forbidden_combination_cannot_be_resolved_to_a_variant(self):
        """Every selection door funnels through get_or_create_variant, so it refuses."""
        await self._setup()
        await self._rule("Forbids", [self.carbon], [self.touring], name="Carbon frames do not take touring wheels.")

        with self.assertRaises(UserError):
            await self.product.get_or_create_variant([self.carbon, self.touring, self.red])

        # A permitted combination still resolves.
        variant, _, _ = await self.product.get_or_create_variant([self.carbon, self.light, self.red])
        self.assertIsNotNone(variant)

    async def test_the_authored_message_is_what_the_user_is_told(self):
        await self._setup()
        await self._rule(
            "Forbids", [self.carbon], [self.touring],
            name="Carbon frames do not take touring wheels.",
        )
        try:
            await self.product.get_or_create_variant([self.carbon, self.touring, self.red])
            self.fail("expected the rule to refuse this combination")
        except UserError as exc:
            self.assertIn("touring wheels", str(exc))

    # -- variant generation ------------------------------------------------------------

    async def test_generation_skips_forbidden_combinations(self):
        await self._setup()
        Variant = get_model("ProductVariant")

        # 2 frames x 2 wheelsets x 2 colours = 8 before any rule.
        await self.product._sync_variants()
        active = await Variant.filter(product=self.product.id, active=True).count()
        self.assertEqual(active, 8)

        # Carbon + Touring removes 2 of them (one per colour).
        await self._rule("Forbids", [self.carbon], [self.touring])
        product = await get_model("Product").filter(id=self.product.id).first()
        active = await Variant.filter(product=product.id, active=True).count()
        self.assertEqual(active, 6)

    async def test_a_new_rule_archives_combinations_already_generated(self):
        """Rules are retroactive — otherwise the forbidden combination stays orderable."""
        await self._setup()
        Variant = get_model("ProductVariant")
        await self.product._sync_variants()

        forbidden = await self.product.find_variant([self.carbon, self.touring, self.red])
        self.assertIsNotNone(forbidden[0])
        self.assertTrue(forbidden[0].active)

        await self._rule("Forbids", [self.carbon], [self.touring])

        still_there = await Variant.filter(id=forbidden[0].id).include_archived().first()
        self.assertFalse(still_there.active, "a newly forbidden combination must be archived")

    async def test_generation_ignores_rules_it_cannot_judge(self):
        """A rule naming a Never-mode option is unanswerable against a variant alone.

        Applying it during generation would drop every variant, since no variant carries a
        Never value. It is enforced at selection time instead, where the whole choice is
        visible.
        """
        await self._setup()
        Attribute = get_model("ProductAttribute")
        Value = get_model("ProductAttributeValue")
        Line = get_model("ProductTemplateAttributeLine")
        Variant = get_model("ProductVariant")

        engraving = await Attribute.create(name="Engraving", default_create_variant="Never")
        engraved = await Value.create(attribute=engraving, name="Engraved")
        await Line.create(product=self.product.id, attribute=engraving,
                          value_ids=[["link", engraved.id]], create_variant="Never")

        # "Carbon requires an engraving" — cannot be judged from a variant's values.
        await self._rule("Requires", [self.carbon], [engraved])

        product = await get_model("Product").filter(id=self.product.id).first()
        active = await Variant.filter(product=product.id, active=True).count()
        self.assertEqual(active, 8, "variant generation must not be gated on a Never-mode value")

        # It still governs an actual selection.
        with self.assertRaises(UserError):
            await product.get_or_create_variant([self.carbon, self.light, self.red])
        variant, _, _ = await product.get_or_create_variant(
            [self.carbon, self.light, self.red, engraved]
        )
        self.assertIsNotNone(variant)


class AttributeLineVariantModeTest(TestCase):
    """The variant-creation mode a new attribute line starts with comes from the attribute.

    The field's own `default="Always"` was what the form filled in, and because that put a
    value in the payload, the seeding in `create()` (which only runs when the key is absent)
    was skipped too. So an attribute configured Dynamic or Never produced a line saying
    Always, and the setting on the attribute appeared to do nothing.
    """

    async def _attribute(self, mode):
        return await get_model("ProductAttribute").create(
            name=f"Attr {mode}", default_create_variant=mode
        )

    async def _product(self):
        return await get_model("Product").create(
            name="Mode Test Product", track_inventory=False, sale_allowed=True
        )

    async def test_picking_an_attribute_seeds_the_mode(self):
        """The interactive path: choosing the attribute fills the mode in."""
        Line = get_model("ProductTemplateAttributeLine")
        for mode in ("Dynamic", "Never", "Always"):
            attribute = await self._attribute(mode)
            product = await self._product()
            line = await Line.new({"product": product.id, "attribute": attribute.id})
            line, _ = await line.trigger_ui_effects("attribute")
            self.assertEqual(line.create_variant, mode, f"failed for {mode}")

    async def test_an_explicit_mode_still_wins_on_create(self):
        """The mode is per-product, so a line may deliberately differ from its attribute."""
        Line = get_model("ProductTemplateAttributeLine")
        attribute = await self._attribute("Dynamic")
        product = await self._product()
        line = await Line.create(
            product=product.id, attribute=attribute.id, create_variant="Never"
        )
        self.assertEqual(line[0].create_variant, "Never")

    async def test_create_without_a_mode_still_seeds_from_the_attribute(self):
        """The non-interactive path (import, API) keeps working."""
        Line = get_model("ProductTemplateAttributeLine")
        attribute = await self._attribute("Dynamic")
        product = await self._product()
        line = await Line.create(product=product.id, attribute=attribute.id)
        self.assertEqual(line[0].create_variant, "Dynamic")

    async def test_the_mode_stands_until_the_attribute_changes(self):
        """The line owns its mode: other writes keep it, a different attribute seeds it again."""
        Line = get_model("ProductTemplateAttributeLine")
        dynamic = await self._attribute("Dynamic")
        never = await self._attribute("Never")
        product = await self._product()
        line = (await Line.create(
            product=product.id, attribute=dynamic.id, create_variant="Always"
        ))[0]
        await line.update(value_ids=[["set", []]])
        line = await Line.filter(id=line.id).first()
        self.assertEqual(line.create_variant, "Always")

        await line.update(attribute=never.id)
        line = await Line.filter(id=line.id).first()
        self.assertEqual(line.create_variant, "Never")
