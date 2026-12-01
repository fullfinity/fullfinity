# SPDX-License-Identifier: Apache-2.0
"""Every document line gives the same subtotal, tax and total for the same inputs.

An order line, the invoice line raised from it, a rental, repair or field-service line, a
subscription and the schedule that bills it, a return, and the till all price a line from
quantity, unit price, discount and taxes. They once assembled those figures each in their
own way and disagreed on whether to round at all, so an invoice could differ by a cent from
the order it came from. Now every one asks `Tax.compute_line`; this pins that the answer
each line STORES is that answer, for an inclusive tax, an exclusive one and a rounding edge.

Lines are built in memory (`Model.new`) and computed directly: the figures are a function of
the line's own fields, so no parent document is needed. A line model whose module is not
installed in this run is left out; the full suite installs them all.
"""

import uuid

from fullfinity.engine.base import get_model
from fullfinity.engine.exceptions import ORMError
from fullfinity.engine.testing import TestCase

# model, fixed vals, how to compute it, quantity field, how to read its total (None: it
# stores only the net), whether the line has a discount
LINE_MODELS = [
    ("SaleOrderLine", {"display_type": "Product"}, lambda l: l.compute_amounts(), "quantity", lambda l: l.price_total, True),
    ("PurchaseOrderLine", {"display_type": "Product"}, lambda l: l.compute_amounts(), "quantity", lambda l: l.price_total, True),
    ("FinancialDocumentLine", {"display_type": "Product"}, lambda l: l.compute_line_total(), "quantity", lambda l: l.total, True),
    ("RentalOrderLine", {"display_type": "Product"}, lambda l: l.compute_amounts(), "quantity", lambda l: l.price_total, True),
    ("RepairOrderLine", {"display_type": "Part"}, lambda l: l.compute_amounts(), "quantity", lambda l: l.price_total, True),
    ("FieldServiceOrderLine", {"display_type": "Part"}, lambda l: l.compute_amounts(), "quantity", lambda l: l.price_total, True),
    ("SubscriptionLine", {}, lambda l: l.compute_subtotal(), "quantity", None, True),
    ("PlanLine", {}, lambda l: l.compute_subtotal(), "quantity", None, True),
    ("RecurringEntryLine", {}, lambda l: l.compute_subtotal(), "quantity", None, False),
    ("PurchaseReturnLine", {}, lambda l: l.compute_amounts(), "quantity", lambda l: l.price_total, False),
    ("PosSaleLine", {}, lambda l: l.calc_line(), "qty", lambda l: l.total, True),
]

# quantity, unit price, discount %, which taxes
CASES = [
    ("an inclusive shelf price", 2, 4.995, 0.0, "inclusive"),
    ("a discounted inclusive price", 3, 3.333, 10.0, "inclusive"),
    ("an exclusive tax on a fractional quantity", 3, 3.333, 0.0, "exclusive"),
    ("a discounted exclusive price", 7, 1.15, 12.5, "exclusive"),
    ("both kinds on one line", 1, 110.0, 0.0, "both"),
]


class TestEveryLineGivesTheSameFigures(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        unique = uuid.uuid4().hex[:6]
        Tax = get_model("Tax")
        inclusive = await Tax.create(
            name=f"Agree Incl {unique}", rate=7.0, computation_method="Inclusive", applies_on="Both"
        )
        exclusive = await Tax.create(name=f"Agree Excl {unique}", rate=20.0, applies_on="Both")
        levy = await Tax.create(name=f"Agree Levy {unique}", rate=5.0, applies_on="Both", sequence=20)
        cls.taxes = {
            "inclusive": [inclusive[0]],
            "exclusive": [exclusive[0]],
            "both": [inclusive[0], levy[0]],
        }

    async def _figures(self, model, vals, compute, qty_field, total_field, quantity, price, discount, taxes):
        line_vals = {**vals, qty_field: quantity, "unit_price": price}
        if discount:
            line_vals["discount"] = discount
        # init_mode=False: only the compute under test runs — a line with no parent cannot
        # answer its other computes (what is left to bill, say), and does not need to.
        line = await get_model(model).new(line_vals, init_mode=False)
        line.taxes = list(taxes)
        await compute(line)
        figures = {"subtotal": line.subtotal}
        if total_field:
            figures["total"] = total_field(line)
        return figures

    async def test_each_line_stores_the_one_answer(self):
        Tax = get_model("Tax")
        checked = []
        for model, vals, compute, qty_field, total_field, has_discount in LINE_MODELS:
            try:
                get_model(model)
            except ORMError:
                continue  # its module is not installed in this run
            checked.append(model)
            for name, quantity, price, discount, kind in CASES:
                if discount and not has_discount:
                    continue
                taxes = self.taxes[kind]
                expected = await Tax.compute_line(taxes, quantity, price, discount)
                figures = await self._figures(
                    model, vals, compute, qty_field, total_field, quantity, price, discount, taxes
                )
                self.assertEqual(figures["subtotal"], expected["subtotal"], f"{model}, {name}: subtotal")
                if total_field:
                    self.assertEqual(figures["total"], expected["total"], f"{model}, {name}: total")
        self.assertIn("FinancialDocumentLine", checked)

    async def test_the_answer_is_rounded_and_adds_up(self):
        Tax = get_model("Tax")
        for name, quantity, price, discount, kind in CASES:
            amounts = await Tax.compute_line(self.taxes[kind], quantity, price, discount)
            self.assertEqual(amounts["total"], round(amounts["subtotal"] + amounts["tax"], 2), name)
            for key in ("subtotal", "tax", "total"):
                self.assertEqual(amounts[key], round(amounts[key], 2), f"{name}: {key}")

    async def test_an_inclusive_price_totals_what_was_entered(self):
        amounts = await get_model("Tax").compute_line(self.taxes["inclusive"], 2, 4.995)
        self.assertEqual((amounts["subtotal"], amounts["tax"], amounts["total"]), (9.34, 0.65, 9.99))
