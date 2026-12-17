# SPDX-License-Identifier: Apache-2.0
"""Guard: a quantity is never rendered as a bare number.

"7" is not an answer to "how much?" — it needs the decimals the unit rounds to and the
unit itself. Both are field-level declarations the frontend reads automatically:

  * ``precision="<uom>__rounding"`` — decimals from the unit, so 7.5 kg doesn't render
    as 8 and 7 units doesn't render as 7.000.
  * ``suffix_field="<uom>"`` — the unit next to the number, everywhere the field appears
    (form, list cell, report) without a view having to hand-write it.

A quantity that declares neither reads as a naked integer wherever it shows up, and the
omission is invisible in review — it looks like a normal Float. So the exemptions are
pinned here: a new quantity field without both fails this test first, which forces the
author either to declare them or to say why the number genuinely has no unit.

Source-scanned rather than registry-scanned so it covers every module on disk, not just
the ones installed in this run (same shape as the clone-allowlist guard).
"""

import ast
import pathlib
import re

from fullfinity.engine.testing import TestCase

SCAN_ROOTS = ("fullfinity/modules", "fullfinity/enterprise", "custom")

# A field is "a quantity" if its name or its label says so.
QUANTITY_NAME = re.compile(r"(^|_)(qty|quantity|quantities)($|_)", re.I)

# Quantities that count something with no unit to state. Format: "<Model>.<field>".
# Everything else must declare precision AND suffix_field.
UNITLESS_QUANTITIES = {
    # The ORM self-test's models exist to exercise field mechanics, not to describe
    # anything in the world — these numbers measure nothing and are never rendered to a
    # user, so there is no unit to print alongside them.
    "OrmForm.quantity",
    "OrmSpoke.quantity",
    "OrmWizard.quantity",
    "OrmWizardLine.quantity",
    # A promo rule is written against whatever its scope matches ("buy 2 kg, get 500 g"
    # as readily as "buy 2, get 1"), and each matching line is read in its own unit — so
    # there is no single unit to print beside the number.
    "Promotion.buy_quantity",
    "Promotion.get_quantity",
    # How many coupon codes to generate — a count of codes, not a measure of anything.
    "IssueCouponWizard.quantity",
    # A bin's ceiling applies to whatever mix of products it holds; no one unit fits.
    "Location.capacity_qty",
    # Route thresholds apply across every product the route moves.
    "RouteStep.min_qty",
    "RouteStep.max_qty",
    # A subscription's quantity on a plan change — now, or scheduled for the end of the period:
    # it is set on every line of the plan priced per unit at once, and each of those lines
    # carries its own unit, so there is no single unit to print beside the number.
    "SubscriptionChangePlanWizard.quantity",
    "Subscription.scheduled_quantity",
    # A line's number of PACKS: the Packaging cell beside it names the pack, and the
    # product's unit belongs to the quantity it multiplies out to, not to the pack count.
    "PurchaseOrderLine.packaging_qty",
    "SaleOrderLine.packaging_qty",
    "TransferLine.packaging_qty",
    "TransferPlan.packaging_qty",
}


def _model_of(node: ast.ClassDef) -> str:
    """The model a class contributes to — its own name, or the `__inherit__` target."""
    for stmt in node.body:
        if (
            isinstance(stmt, ast.Assign)
            and isinstance(stmt.targets[0], ast.Name)
            and stmt.targets[0].id == "__inherit__"
            and isinstance(stmt.value, ast.Constant)
        ):
            return stmt.value.value
    return node.name


def _scan_quantity_fields():
    """Every quantity-shaped Float/Integer on disk -> {"<Model>.<field>": (declared?, path)}."""
    found = {}
    for root in SCAN_ROOTS:
        root_path = pathlib.Path(root)
        if not root_path.is_dir():
            continue
        for path in root_path.rglob("*.py"):
            if "/tests/" in str(path):
                continue
            try:
                tree = ast.parse(path.read_text())
            except SyntaxError:
                continue
            for node in ast.walk(tree):
                if not isinstance(node, ast.ClassDef):
                    continue
                model = _model_of(node)
                for stmt in node.body:
                    if not isinstance(stmt, ast.Assign) or not isinstance(stmt.value, ast.Call):
                        continue
                    target = stmt.targets[0]
                    if not isinstance(target, ast.Name):
                        continue
                    func = stmt.value.func
                    kind = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
                    if kind not in ("Float", "Integer"):
                        continue
                    kwargs = {kw.arg for kw in stmt.value.keywords}
                    label = next(
                        (
                            kw.value.value
                            for kw in stmt.value.keywords
                            if kw.arg == "description" and isinstance(kw.value, ast.Constant)
                        ),
                        "",
                    )
                    if not (QUANTITY_NAME.search(target.id) or QUANTITY_NAME.search(str(label))):
                        continue
                    declared = "precision" in kwargs and bool({"suffix_field", "suffix"} & kwargs)
                    key = f"{model}.{target.id}"
                    # A model can be extended by several fragments; one declaration is enough.
                    if not found.get(key, (False, None))[0]:
                        found[key] = (declared, str(path))
    return found


class TestQuantityUnits(TestCase):
    async def test_every_quantity_declares_precision_and_unit(self):
        found = _scan_quantity_fields()

        undeclared = sorted(
            f"{key} ({path})"
            for key, (declared, path) in found.items()
            if not declared and key not in UNITLESS_QUANTITIES
        )
        self.assertEqual(
            undeclared,
            [],
            f"These quantity fields render as bare numbers: {undeclared}. Declare "
            f"`precision=\"<uom>__rounding\"` and `suffix_field=\"<uom>\"` on each (add a "
            f"non-stored `uom = ManyToOne(\"UoM\", related_field=\"…__uom\", store=False)` "
            f"if the model has no unit yet, deriving it from the product). If the number "
            f"genuinely counts something unitless, add it to UNITLESS_QUANTITIES in this "
            f"file with a comment saying why.",
        )

    async def test_unitless_exemptions_still_exist(self):
        """A stale exemption hides the next real one — drop it when the field changes."""
        found = _scan_quantity_fields()
        stale = sorted(
            key
            for key in UNITLESS_QUANTITIES
            if key not in found or found[key][0]
        )
        self.assertEqual(
            stale,
            [],
            f"These UNITLESS_QUANTITIES entries are gone or now declare a unit: {stale}. "
            f"Remove them from the set.",
        )
