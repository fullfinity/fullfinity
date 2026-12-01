# SPDX-License-Identifier: Apache-2.0
"""A product setting must be answerable from the VARIANT form.

Every document line — sales, purchase, POS receipt, manufacturing — points at a
ProductVariant, so that is the form a user opens when they question how the line behaved. A
setting declared only on the Product template is invisible exactly where it gets questioned.

The convention that fixes it already exists: ProductVariant declares a writable
`related_field="product__<name>"` proxy and its form shows it. This pins that convention so a
newly added template field can't quietly skip it — the failure names the field and the module,
and the fix is the proxy, not an allowlist entry (the allowlist is for the handful of fields
that are structurally about the template itself).

Static: reads the composed model registry and the composed form archs from the repo, so it
covers every module — optional, bridge and enterprise — without installing them.
"""

import os

import fullfinity
from fullfinity.engine.schema_baseline import build_model_registry
from fullfinity.engine.testing import TestCase
from fullfinity.engine.view_gate import compose_model_forms

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(fullfinity.__file__)))

# Fields that are about the TEMPLATE ITSELF, not a setting that describes the item being sold.
# Proxying one onto a variant would be circular or meaningless — a variant cannot carry the
# list of attribute lines that generates it.
TEMPLATE_ONLY = {
    "attribute_lines",   # defines the variant set
    "configurable",      # whether choosing from that set is required to order. A variant IS
                         # the finished choice, so the question does not arise for one.
    "configuration_rules",  # which members of that set may exist. A variant IS one
                            # combination — by the time you hold one the rules have already
                            # decided it is permitted, so proxying them onto it would show a
                            # user constraints about combinations they are not looking at.
    "has_variants",      # whether that set exists
    "variant_count",     # how big it is
    "rental_pricings",   # one duration-price table for the product
    "cost_price",        # the product's BASE/default cost; a variant tells its own cost story
                         # via `cost` (absolute override, blank=inherit) + `average_cost`, so
                         # there is deliberately no `cost_price` proxy on the variant.
}

# Bookkeeping the ORM/framework owns, never a user-facing product setting.
_INFRASTRUCTURE = {"id", "created_date", "updated_date", "created_by", "updated_by"}


def _field_names(node, out):
    if isinstance(node, dict):
        if node.get("type") in ("field", "linkButton", "statusbar") and node.get("name"):
            out.add(node["name"])
        for value in node.values():
            _field_names(value, out)
    elif isinstance(node, list):
        for item in node:
            _field_names(item, out)


def _shown_fields(model_name):
    shown = set()
    for arch in compose_model_forms(REPO_ROOT, model_name).values():
        _field_names(arch, shown)
    return shown


class VariantSurfacesTemplateSettingsTest(TestCase):

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        registry = await build_model_registry()
        cls.product_fields = registry["Product"]["fields"]
        cls.variant_fields = registry["ProductVariant"]["fields"]
        cls.on_product_form = _shown_fields("Product")
        cls.on_variant_form = _shown_fields("ProductVariant")

    def _template_settings(self):
        """Product fields a user can actually see/set on the product form."""
        return {
            name for name in self.product_fields
            if name in self.on_product_form
            and name not in _INFRASTRUCTURE
            and name not in TEMPLATE_ONLY
        }

    async def test_every_template_setting_exists_on_the_variant(self):
        missing = sorted(n for n in self._template_settings() if n not in self.variant_fields)
        self.assertEqual(
            missing, [],
            "Product fields with no ProductVariant counterpart — a user reaching this product "
            "from a document line cannot see them. Add a "
            "`related_field=\"product__<name>\"` proxy on ProductVariant (writable unless the "
            "value is computed), or add the field to TEMPLATE_ONLY if it is genuinely about "
            f"the template itself: {missing}",
        )

    async def test_every_template_setting_is_on_the_variant_form(self):
        missing = sorted(
            n for n in self._template_settings()
            if n in self.variant_fields and n not in self.on_variant_form
        )
        self.assertEqual(
            missing, [],
            "ProductVariant declares these but its form never shows them, so they stay "
            f"invisible where they are questioned. Add them to the variant form: {missing}",
        )

    async def test_the_allowlist_stays_honest(self):
        """Every TEMPLATE_ONLY entry is still a real Product field — no stale exemptions."""
        stale = sorted(n for n in TEMPLATE_ONLY if n not in self.product_fields)
        self.assertEqual(stale, [], f"TEMPLATE_ONLY names fields Product no longer has: {stale}")
