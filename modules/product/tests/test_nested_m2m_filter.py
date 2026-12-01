# SPDX-License-Identifier: Apache-2.0
"""
Regression: filtering through a to-many relation with an `__id__in` terminal.

A path like `attribute_lines__value_ids__id__in=[...]` traverses a OneToMany
(attribute_lines) then a ManyToMany (value_ids) and filters the final model's id.
The IN/NOT IN query builder used to short-circuit at the first relation and filter
that relation's OWN id column, so the filter matched the wrong records entirely
(e.g. a product whose *attribute line* happened to have the same id as the value
being searched for). The ecommerce shop's attribute facet filters are built on
exactly this path, so a "Bamboo" filter returned an unrelated product / no products.

The fix routes multi-hop to-many IN filters through the shared path resolver (the
same one `filter(... = ...)` already used), so the through/child joins are built.

Run with:
    ./fullfinity-server -c config.yaml -db <db> test --module product -k test_nested_m2m_filter
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.Q import Q
from fullfinity.engine.base import get_model


class TestNestedToManyIdFilter(TestCase):
    async def setUp(self):
        Product = get_model("Product")
        ProductAttribute = get_model("ProductAttribute")
        ProductAttributeValue = get_model("ProductAttributeValue")
        PTAL = get_model("ProductTemplateAttributeLine")

        # Two attributes, each with two values.
        self.finish = await ProductAttribute.create(name="TF Finish", display_type="Pills")
        self.bamboo = await ProductAttributeValue.create(attribute=self.finish, name="TF Bamboo")
        self.walnut = await ProductAttributeValue.create(attribute=self.finish, name="TF Walnut")

        self.upholstery = await ProductAttribute.create(name="TF Upholstery", display_type="Radio")
        self.mesh = await ProductAttributeValue.create(attribute=self.upholstery, name="TF Mesh")
        self.fabric = await ProductAttributeValue.create(attribute=self.upholstery, name="TF Fabric")

        # Desk uses Finish (Bamboo/Walnut); Chair uses Upholstery (Mesh/Fabric).
        self.desk = await Product.create(name="TF Desk", sale_price=100.0)
        self.chair = await Product.create(name="TF Chair", sale_price=100.0)

        # Create the chair's line FIRST so its line id is the lowest — this is what
        # exposed the original bug: the old code filtered the line's id, so searching
        # for a *value* id equal to that line id returned the chair.
        await PTAL.create(
            product=self.chair,
            attribute=self.upholstery,
            value_ids=[["set", [self.mesh.id, self.fabric.id]]],
            create_variant="Never",
        )
        await PTAL.create(
            product=self.desk,
            attribute=self.finish,
            value_ids=[["set", [self.bamboo.id, self.walnut.id]]],
            create_variant="Never",
        )

    async def _ids(self, qs):
        return sorted(p.id for p in await qs.all())

    async def test_value_id_in_matches_owning_product(self):
        Product = get_model("Product")
        # Bamboo belongs to the desk only.
        got = await self._ids(Product.filter(attribute_lines__value_ids__id__in=[self.bamboo.id]))
        self.assertIn(self.desk.id, got)
        self.assertNotIn(self.chair.id, got)

    async def test_value_id_in_does_not_leak_via_line_id(self):
        # The core regression: a value id must never match a product merely because it
        # equals some attribute LINE's id. Mesh/Fabric belong to the chair, so searching
        # those must return the chair, never the desk.
        Product = get_model("Product")
        got = await self._ids(
            Product.filter(attribute_lines__value_ids__id__in=[self.mesh.id, self.fabric.id])
        )
        self.assertIn(self.chair.id, got)
        self.assertNotIn(self.desk.id, got)

    async def test_grid_filter_shape_attribute_and_value(self):
        # The exact shape the shop grid builds: attribute + value in one filter call.
        Product = get_model("Product")
        got = await self._ids(
            Product.filter(
                attribute_lines__attribute__id__eq=self.finish.id,
                attribute_lines__value_ids__id__in=[self.bamboo.id],
            )
        )
        self.assertEqual(got, [self.desk.id])

    async def test_multi_value_in(self):
        Product = get_model("Product")
        got = await self._ids(
            Product.filter(attribute_lines__value_ids__id__in=[self.bamboo.id, self.walnut.id])
        )
        self.assertEqual(got, [self.desk.id])

    async def test_q_object_path_matches_kwarg_path(self):
        # Q(...) and kwargs must resolve identically for the same nested path.
        Product = get_model("Product")
        got = await self._ids(Product.filter(Q(attribute_lines__value_ids__id__in=[self.walnut.id])))
        self.assertEqual(got, [self.desk.id])

    async def test_nested_via_variants_m2m(self):
        # The same nested-to-many shape one level deeper (O2M variants -> M2M values).
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        variant = await ProductVariant.create(product=self.desk, attribute_values=[["link", self.bamboo.id]])
        self.assertIsNotNone(variant)
        got = await self._ids(Product.filter(variants__attribute_values__id__in=[self.bamboo.id]))
        self.assertIn(self.desk.id, got)
        self.assertNotIn(self.chair.id, got)
