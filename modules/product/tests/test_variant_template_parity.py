# SPDX-License-Identifier: Apache-2.0
"""Guard: the variant form is a peer editing surface, and parity with the template is pinned.

A `ProductVariant` form is what opens from a sales order line, a purchase receipt, the POS
register and the stock screens — most users touch it far more often than the template. So a
field mirrored from the product (`related_field="product__…"`) has to be editable there and
propagate back on save, and an effect that fires on the template has to fire here too.

Two dev footguns make that quietly false, and both are invisible in review:

1. **`related_field` defaults to `readonly=True`.** Omit `readonly=False` and the field
   renders locked and never writes back — one flag in a column of otherwise-editable flags,
   with no explanation. This is how `is_kit` shipped unsettable beside Track Inventory.
2. **A `ui_effect` on `Product` does not fire for `ProductVariant`.** They are different
   models. `ProductVariant` had none at all, so unticking Track Inventory on a variant left
   `allow_negative_stock` set while the same edit on the template cleared it — the same data
   reachable two ways with two outcomes.

Both are pinned below. Adding a mirrored field without `readonly=False`, or an effect on one
model but not the other, fails here first — which forces a reviewer to confirm the field is
genuinely derived rather than merely forgotten.

Source-scanned rather than registry-scanned so it covers every module on disk, not just the
ones installed in this run.

Run with:
    ./fullfinity-server -c config.yaml test --module product -k parity
"""

import ast
import pathlib
import re

from fullfinity.engine.testing import TestCase

SCAN_ROOTS = ("fullfinity/modules", "fullfinity/enterprise", "custom")

# Mirrored fields that are DERIVED and so legitimately read-only on the variant. Anything
# a user could reasonably want to change from the variant form does NOT belong here.
# Format: "<field>". Keep sorted, with the reason.
DERIVED_READONLY = {
    "company",                     # multi-company isolation: the product owns it
    "costing_method",              # proxy for the category's method, for `visible:` rules
    "currency",                    # follows the company
    "has_supply_routes",           # UI-visibility helper computed from the routes
    "is_subscription",             # commercial shape of the template
    "name",                        # the variant's identity is its SKU + attribute values
    "recurring_plan",              # ditto is_subscription
    "replenish_methods_summary",   # read-only echo of the Supply Method checkboxes
    "sale_price",                  # base price; the variant's effective price adds surcharges
}

_FIELD_RE = re.compile(r"\n    (\w+) = (\w+)\((.*?)\n    \)", re.S)


def _variant_model_files():
    for root in SCAN_ROOTS:
        for path in pathlib.Path(root).rglob("models/product_variant*.py"):
            yield path


def _product_model_files():
    for root in SCAN_ROOTS:
        for path in pathlib.Path(root).rglob("models/product.py"):
            yield path
        for path in pathlib.Path(root).rglob("models/product_*.py"):
            if "variant" not in path.name:
                yield path


def _ui_effect_triggers(path):
    """Field names any `@Model.ui_effect(...)` on this file reacts to."""
    triggers = set()
    for match in re.finditer(r"@Model\.ui_effect\(([^)]*)\)", path.read_text()):
        triggers |= set(re.findall(r'"(\w+)"', match.group(1)))
    return triggers


class TestVariantTemplateParity(TestCase):
    def test_mirrored_variant_fields_are_writable(self):
        """Every `product__` mirror is editable and writes back, unless deliberately derived."""
        offenders = []
        for path in _variant_model_files():
            source = path.read_text()
            for match in _FIELD_RE.finditer(source):
                name, body = match.group(1), match.group(3)
                if 'related_field="product__' not in body:
                    continue
                explicit = re.search(r"readonly\s*=\s*(True|False)", body)
                writable = bool(explicit) and explicit.group(1) == "False"
                if writable or name in DERIVED_READONLY:
                    continue
                reason = (
                    "readonly=True" if explicit else "no readonly= (defaults to True for related_field)"
                )
                offenders.append(f"{path}:{name} — {reason}")

        self.assertEqual(
            offenders,
            [],
            "These mirrored fields are read-only on the variant form, so a user can see them "
            "but not set them:\n  "
            + "\n  ".join(offenders)
            + "\n\nAdd `readonly=False` so the edit propagates to the template, or add the "
            "field to DERIVED_READONLY with the reason it is genuinely derived.",
        )

    def test_ui_effects_exist_on_both_product_and_variant(self):
        """An effect on one model must exist on the other when the field is mirrored."""
        product_triggers = set()
        for path in _product_model_files():
            product_triggers |= _ui_effect_triggers(path)

        variant_triggers = set()
        mirrored = set()
        for path in _variant_model_files():
            variant_triggers |= _ui_effect_triggers(path)
            mirrored |= set(re.findall(r'related_field="product__(\w+)"', path.read_text()))

        # Only fields the variant actually mirrors can have a counterpart effect there.
        missing_on_variant = sorted((product_triggers - variant_triggers) & mirrored)
        self.assertEqual(
            missing_on_variant,
            [],
            "These fields have a ui_effect on Product but none on ProductVariant, so the same "
            "edit behaves differently depending on which form the user opened: "
            f"{missing_on_variant}. Mirror the effect on ProductVariant.",
        )

        missing_on_product = sorted((variant_triggers - product_triggers) & mirrored)
        self.assertEqual(
            missing_on_product,
            [],
            "These fields have a ui_effect on ProductVariant but none on Product: "
            f"{missing_on_product}. Mirror it, or the template form is the one that misbehaves.",
        )
