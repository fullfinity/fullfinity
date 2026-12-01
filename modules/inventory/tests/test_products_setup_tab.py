# SPDX-License-Identifier: Apache-2.0
"""The Products setup tab carries the catalog, and inventory widens its gate without erasing it.

Catalog reference data (categories, attributes, units of measure) used to be reachable only
through the Inventory app — two menus plus two links on the Inventory tab. Sales and Purchase
depend on `product` and NOT on `inventory`, so a company selling services had products,
categories and units of measure with nowhere to configure any of them. The links now live on the
Products tab that `product` itself contributes.

`product` gates that tab to core_admin; `inventory` adds inventory_manager_group with a list
command. Asserting BOTH survive is the point — an assignment would silently drop core_admin, and
nothing would error.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.context import get_model
from fullfinity.engine.action_builder import resolve_inheritance


def _find(node, predicate):
    """First node in an arch satisfying `predicate`, depth-first."""
    if isinstance(node, dict):
        if predicate(node):
            return node
        for value in node.values():
            found = _find(value, predicate)
            if found is not None:
                return found
    elif isinstance(node, list):
        for value in node:
            found = _find(value, predicate)
            if found is not None:
                return found
    return None


def _collect(node, predicate, out=None):
    out = [] if out is None else out
    if isinstance(node, dict):
        if predicate(node):
            out.append(node)
        for value in node.values():
            _collect(value, predicate, out)
    elif isinstance(node, list):
        for value in node:
            _collect(value, predicate, out)
    return out


class ProductsSetupTabTests(TestCase):
    async def _products_tab(self):
        UiView = get_model("UiView")
        base = await UiView.filter(identifier="configuration_form_view").first()
        self.assertIsNotNone(base, "configuration_form_view is missing")
        resolved = await resolve_inheritance(base)
        tab = _find(
            resolved.arch,
            lambda n: n.get("type") == "tab" and n.get("name") == "product",
        )
        self.assertIsNotNone(tab, "Products tab missing from the composed settings form")
        return tab

    async def test_tab_gate_keeps_both_contributors(self):
        groups = (await self._products_tab())["properties"].get("groups") or []
        self.assertIn("core_admin", groups, "product's own gate was overwritten")
        self.assertIn("inventory_manager_group", groups, "inventory's contribution did not land")

    async def test_setup_panel_carries_the_catalog(self):
        tab = await self._products_tab()
        panel = _find(tab, lambda n: n.get("anchor") == "products_setup")
        self.assertIsNotNone(panel, "Products tab has no Setup panel")
        actions = {
            link["properties"].get("action")
            for link in _collect(panel, lambda n: n.get("type") == "settingsLink")
        }
        self.assertEqual(
            actions,
            {
                "product_category_action",
                "product_tag_action",
                "product_attribute_action",
                "uom_action",
                "uom_category_action",
            },
        )

    async def test_catalog_config_is_not_a_menu(self):
        """Configuration models are reached from the setup screen, never their own menus."""
        UiMenu = get_model("UiMenu")
        stale = await UiMenu.filter(
            identifier__in=[
                "inventory_product_attributes_menu",
                "inventory_config_product_categories_menu",
            ]
        ).all()
        self.assertEqual([m.identifier for m in stale], [])

    async def test_uom_links_left_the_inventory_tab(self):
        """One home each — the Inventory tab keeps stock-side setup only."""
        UiView = get_model("UiView")
        base = await UiView.filter(identifier="configuration_form_view").first()
        resolved = await resolve_inheritance(base)
        inventory_setup = _find(resolved.arch, lambda n: n.get("anchor") == "inventory_setup")
        self.assertIsNotNone(inventory_setup)
        actions = {
            link["properties"].get("action")
            for link in _collect(inventory_setup, lambda n: n.get("type") == "settingsLink")
        }
        self.assertNotIn("uom_action", actions)
        self.assertNotIn("uom_category_action", actions)
