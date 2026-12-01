# SPDX-License-Identifier: Apache-2.0
"""A browse facet can follow single-record relations — `product__category` on a variant.

A variant's own `category` is a non-stored passthrough with no column to count by, so its
Search view facets on the template's category through the stored `product` relation. The
facet endpoint resolves the path and groups through the join; UiView validation guarantees
every hop is a stored ManyToOne/OneToOne and refuses a path ending on a ManyToMany (which the
counting cannot follow).

Run with:
    ./fullfinity-server -c config.yaml test --module product -k facet_through_relation
"""

import uuid

from fullfinity.engine.api.api import FilterPanelPayload, compute_filter_panel_values
from fullfinity.engine.base import *
from fullfinity.engine.testing import TestCase


class FacetThroughRelationTest(TestCase):
    async def setUp(self):
        await super().setUp()
        unique = uuid.uuid4().hex[:6]
        Category = get_model("ProductCategory")
        Product = get_model("Product")
        self.desks = await Category.create(name=f"Desks {unique}")
        self.lamps = await Category.create(name=f"Lamps {unique}")
        self.variant_ids = []
        for name, category in (("Oak Desk", self.desks), ("Pine Desk", self.desks), ("Arc Lamp", self.lamps)):
            product = await Product.create(
                name=f"{name} {unique}", default_code=f"{name[:3]}{unique}",
                category=category.id, track_inventory=False,
            )
            self.variant_ids.append((await product.sole_variant()).id)

    async def _counts(self, field_filters=None):
        result = await compute_filter_panel_values(
            "ProductVariant",
            FilterPanelPayload(
                fields=["product__category"],
                filter_str=f"Q(id__in=[{', '.join(map(str, self.variant_ids))}])",
                field_filters=field_filters,
            ),
        )
        facet = result.get("product__category") or {}
        return facet.get("field_type"), {v["id"]: v["count"] for v in facet.get("values", [])}

    async def test_variants_are_counted_by_their_template_category(self):
        field_type, counts = await self._counts()
        # The type the client builds its clause from — a path facet is not in the
        # variant's registry, so this is the only place it learns it.
        self.assertEqual(field_type, "ManyToOne")
        self.assertEqual(counts, {self.desks.id: 2, self.lamps.id: 1})

    async def test_the_clause_a_selection_builds_filters_variants(self):
        # What the panel sends when Desks is ticked (FilterContext.buildPanelFieldClause).
        found = await get_model("ProductVariant").filter(
            Q(product__category=self.desks.id), id__in=self.variant_ids
        ).count()
        self.assertEqual(found, 2)


class FacetPathValidationTest(TestCase):
    async def _search_view(self, panel):
        return await get_model("UiView").create(
            name="probe_facet_path",
            identifier="probe_facet_path",
            type="Search",
            model="ProductVariant",
            arch=[{"type": "browsepanel", "name": panel, "description": "Probe"}],
        )

    async def test_a_path_through_a_to_one_relation_is_accepted(self):
        self.assertIsNotNone(await self._search_view("product__category"))

    async def test_an_unknown_hop_is_refused(self):
        with self.assertRaises(UserError) as caught:
            await self._search_view("product__categry")
        self.assertIn("unknown field", str(caught.exception))

    async def test_a_path_ending_on_a_many_to_many_is_refused(self):
        with self.assertRaises(UserError) as caught:
            await self._search_view("product__tags")
        self.assertIn("ManyToMany", str(caught.exception))

    async def test_a_path_through_a_collection_is_refused(self):
        # `product__variants` is a OneToMany — a facet can only follow single-record hops.
        with self.assertRaises(UserError) as caught:
            await self._search_view("product__variants__barcode")
        self.assertIn("single-record", str(caught.exception))
