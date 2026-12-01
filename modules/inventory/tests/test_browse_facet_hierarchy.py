# SPDX-License-Identifier: Apache-2.0
"""Drill-down browse facets for tree-structured relations.

A `browsepanel` field that ASKS for a drill-down (`properties.tree`, carried to the
API as `tree_fields`) and whose target model opts into the hierarchy primitive
(`_parent_field`) is returned as a tree — every value-bearing node plus the
ancestors needed to connect them — with counts rolled up the subtree. Two
roll-up rules, because the two relation kinds mean different things:

* ManyToOne — each record sits in exactly one node, so the subtree count sums.
* ManyToMany — a record may carry several nodes in the same subtree, so the
  count unions record ids. Summing here inflates a parent past the number of
  records the facet can actually show (a record tagged with two sibling
  categories counted twice under their parent), which is what the M2M branch
  did before it grew hierarchy support at all: it returned a flat list, so a
  tree-backed M2M facet had no drill-down despite the docs promising one.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.api.api import FilterPanelPayload, compute_filter_panel_values


class BrowseFacetHierarchyTestBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        ProductCategory = get_model("ProductCategory")

        cls.root = (await ProductCategory.create(name="FacetRoot"))[0]
        cls.child_a = (await ProductCategory.create(name="FacetChildA", parent=cls.root))[0]
        cls.child_b = (await ProductCategory.create(name="FacetChildB", parent=cls.root))[0]

    @staticmethod
    def by_id(values):
        return {v["id"]: v for v in values}


class TestManyToManyFacetHierarchy(BrowseFacetHierarchyTestBase):
    """InventoryCount.categories is a M2M onto the ProductCategory tree."""

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Warehouse = get_model("Warehouse")
        InventoryCount = get_model("InventoryCount")

        cls.admin = await cls.ensure_admin_user()
        warehouse = await Warehouse.filter().first()
        if warehouse is None:
            # Loud, not skipped: inventory ships a warehouse, so its absence is a
            # broken install, and a skip here would read as "the facet works".
            raise AssertionError("expected a warehouse fixture from the inventory install")
        await warehouse.fetch_related("location_stock")
        location = warehouse.location_stock

        async def count(name, categories):
            return await InventoryCount.create(
                name=name,
                location=location,
                assigned_to=cls.admin,
                count_type="Partial",
                categories=[["link", [c.id for c in categories]]],
            )

        # One record carries BOTH children: it must count once under the root.
        await count("FACETTEST-a", [cls.child_a])
        await count("FACETTEST-ab", [cls.child_a, cls.child_b])
        await count("FACETTEST-b", [cls.child_b])

    async def facet(self):
        result = await compute_filter_panel_values(
            "InventoryCount",
            FilterPanelPayload(
                fields=["categories"],
                filter_str="Q(name__startswith='FACETTEST')",
                # The drill-down is opt-in: the panel asks for it with
                # `properties.tree`, because a self-referential FK is not always a
                # taxonomy (Employee.manager is a reporting line). Declaring
                # _parent_field alone is deliberately not enough.
                tree_fields=["categories"],
            ),
        )
        return result["categories"]

    async def test_m2m_tree_target_returns_a_drill_down(self):
        facet = await self.facet()
        self.assertTrue(facet["hierarchical"], "M2M onto a tree must drill down, not go flat")

        nodes = self.by_id(facet["values"])
        # The root holds no records directly and is still present, so the user
        # can drill through it to the children that do.
        self.assertIn(self.root.id, nodes)
        self.assertEqual(nodes[self.child_a.id]["parent"], self.root.id)
        self.assertEqual(nodes[self.child_b.id]["parent"], self.root.id)
        # parent_path is what the panel turns into a descendant filter.
        self.assertTrue(nodes[self.child_a.id]["parent_path"].startswith(nodes[self.root.id]["parent_path"]))

    async def test_m2m_rollup_counts_each_record_once(self):
        nodes = self.by_id((await self.facet())["values"])
        self.assertEqual(nodes[self.child_a.id]["count"], 2)  # -a, -ab
        self.assertEqual(nodes[self.child_b.id]["count"], 2)  # -b, -ab
        # 3 records, not 4: -ab sits under both children but is ONE record.
        self.assertEqual(nodes[self.root.id]["count"], 3)


class TestManyToManyFacetScoping(TestCase):
    """A M2M facet counts records the list would actually show.

    The junction table carries no `active` flag and no record rules, so counting
    its rows directly reports records the user can't open — a facet reading 3
    that lists 2 when clicked. Product.tags is the flat (non-tree) M2M path, so
    this pins the scoping for both shapes.
    """

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Product = get_model("Product")
        ProductTag = get_model("ProductTag")

        cls.tag = (await ProductTag.create(name="FacetScopeTag"))[0]
        cls.products = [
            (await Product.create(name=f"FACETSCOPE-{i}", tags=[["link", [cls.tag.id]]]))[0] for i in range(3)
        ]
        await cls.products[0].update(active=False)

    async def test_archived_records_are_not_counted(self):
        result = await compute_filter_panel_values("Product", FilterPanelPayload(fields=["tags"]))
        counts = {v["id"]: v["count"] for v in result["tags"]["values"]}
        # 3 products carry the tag; one is archived and the list won't show it.
        self.assertEqual(counts.get(self.tag.id), 2)


class TestManyToOneFacetHierarchy(BrowseFacetHierarchyTestBase):
    """Product.category is a M2O onto the same tree — counts sum, not union."""

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Product = get_model("Product")
        for name, category in (
            ("FACETPROD-a1", cls.child_a),
            ("FACETPROD-a2", cls.child_a),
            ("FACETPROD-b1", cls.child_b),
        ):
            await Product.create(name=name, category=category)

    async def test_m2o_rollup_sums_the_subtree(self):
        result = await compute_filter_panel_values(
            "Product",
            FilterPanelPayload(
                fields=["category"],
                filter_str="Q(name__startswith='FACETPROD')",
                tree_fields=["category"],
            ),
        )
        facet = result["category"]
        self.assertTrue(facet["hierarchical"])

        nodes = self.by_id(facet["values"])
        self.assertEqual(nodes[self.child_a.id]["count"], 2)
        self.assertEqual(nodes[self.child_b.id]["count"], 1)
        self.assertEqual(nodes[self.root.id]["count"], 3)
