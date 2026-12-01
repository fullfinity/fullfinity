# SPDX-License-Identifier: Apache-2.0
"""
Screen contracts of Manufacturing that nothing raises on when they break.

- A "Manufacturing Orders" stat button on a screen of ANOTHER app (a product, a variant, a
  sale order) names the Manufacturing group. Its count is fetched for every reader, so
  without the group a user who has no Manufacturing access cannot open the record at all.
- The lists a confirmed order shows as a record of what was decided — its component demand,
  its work orders — and the Produce panel's component grid offer neither "Add an item" nor a
  per-row delete. `editable: false` does not remove either; each renders without complaint.

Static: reads the composed form archs from the repo.

Run with:
    ./fullfinity-server -c config.yaml test --module mrp -k "test_mrp_view_contracts"
"""

import os

import yaml

import fullfinity
from fullfinity.engine.testing import TestCase
from fullfinity.engine.view_gate import compose_forms_for_models

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))
MRP_DIR = os.path.join(REPO_ROOT, "fullfinity", "modules", "mrp")


def _nodes(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _nodes(value)
    elif isinstance(node, list):
        for item in node:
            yield from _nodes(item)


def _field_node(arch, name):
    for node in _nodes(arch):
        if node.get("type") == "field" and node.get("name") == name:
            return node
    return None


class MrpViewContractsTest(TestCase):

    async def test_manufacturing_stat_buttons_name_the_manufacturing_group(self):
        forms = compose_forms_for_models(REPO_ROOT, ["Product", "ProductVariant", "SaleOrder"])
        found = []
        for model, views in forms.items():
            for identifier, arch in views.items():
                for node in _nodes(arch):
                    if node.get("type") != "linkButton" or node.get("name") != "mo_count":
                        continue
                    found.append((model, identifier))
                    groups = (node.get("properties") or {}).get("groups") or []
                    self.assertIn(
                        "mrp_user_group", groups,
                        f"{identifier} ({model}): the Manufacturing Orders button declares no "
                        f"Manufacturing group",
                    )
        self.assertEqual({model for model, _ in found}, {"Product", "ProductVariant", "SaleOrder"})

    async def test_confirmed_order_lists_cannot_add_or_remove_rows(self):
        arch = compose_forms_for_models(REPO_ROOT, ["ManufacturingOrder"])["ManufacturingOrder"][
            "manufacturing_order_form_view"
        ]
        for name in ("component_plans", "work_orders"):
            props = _field_node(arch, name)["properties"]
            self.assertIs(props.get("create"), False, f"{name} offers Add an item")
            self.assertIs(props.get("delete"), False, f"{name} offers a row delete")

    async def test_produce_grid_cannot_add_or_remove_components(self):
        with open(os.path.join(MRP_DIR, "views", "produce_wizard_views.yaml")) as f:
            views = yaml.safe_load(f)
        wizard = next(v for v in views if v["identifier"] == "produce_wizard_form_view")
        props = _field_node(wizard["arch"], "component_lines")["properties"]
        self.assertIs(props.get("create"), False)
        self.assertIs(props.get("delete"), False)
